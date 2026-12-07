"""Tests of the simulated labware transport, door, sealer, peeler, barcode reader, pH meter and
conductivity meter mixins.

Nothing here asserts against real time.  The models run on test clocks:

* :class:`_JumpClock` - simulated time jumps ahead whenever something sleeps on it, so a command
  awaited by the test returns at once and its duration can be read off exactly.  With ``late``,
  every sleep overshoots by that much, as the timers of a real machine do in simulated time when
  ``time_scale`` is large: what may then change is when a command returns, never what it does.
* :class:`_SteppedClock` - simulated time moves only when the test moves it, so a test can stop a
  command at any simulated moment, look, interfere (cancel it, stop the device, drop the plate)
  and go on.

The conformance kit and one sanity test run on the devices' own clock; they assert outcomes, and
durations only with bounds that no slow machine can break.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import math
import random
from collections.abc import Awaitable, Mapping, Sequence
from typing import Any, ClassVar, Literal, TypeVar

import pytest
from pydantic import ConfigDict

from labmux.capabilities.barcode_reading import BarcodeReading
from labmux.capabilities.conductivity_sensing import ConductivitySensing
from labmux.capabilities.door_control import DoorControl
from labmux.capabilities.labware_transport import LabwareTransport
from labmux.capabilities.ph_sensing import PhSensing
from labmux.capabilities.plate_peeling import PlatePeeling
from labmux.capabilities.plate_sealing import PlateSealing
from labmux.capability import capability_spec, class_interface
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    CommandTimeoutError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
)
from labmux.registry import Registry
from labmux.sim.barcode_reading import SimBarcodeReading
from labmux.sim.base import SimClock, SimDevice, SimOptions
from labmux.sim.conductivity_sensing import SimConductivitySensing
from labmux.sim.door_control import SimDoorControl
from labmux.sim.labware_transport import SimLabwareTransport
from labmux.sim.ph_sensing import SimPhSensing
from labmux.sim.plate_peeling import SimPlatePeeling
from labmux.sim.plate_sealing import SimPlateSealing
from labmux.sim.twin import build_twin
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio

_T = TypeVar("_T")
_D = TypeVar("_D", bound=Device)


# -- clocks -------------------------------------------------------------------------


class _JumpClock(SimClock):
    """Simulated time that jumps ahead whenever something sleeps on it."""

    def __init__(self, late: float = 0.0) -> None:
        super().__init__(1.0)
        self.t = 0.0
        self.late = late  # how far every sleep overshoots (simulated seconds)

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds) + self.late
        await asyncio.sleep(0)

    def advance(self, seconds: float) -> None:
        self.t += seconds


async def _settle() -> None:
    """Let every task run until it waits for something again."""
    for _ in range(8):
        await asyncio.sleep(0)


class _SteppedClock(SimClock):
    """Simulated time that moves only when the test moves it."""

    def __init__(self) -> None:
        super().__init__(1.0)
        self.t = 0.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._count = 0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._count += 1
        heapq.heappush(self._sleepers, (self.t + max(0.0, seconds), self._count, future))
        await future

    def _wake_next(self) -> None:
        due, _, future = heapq.heappop(self._sleepers)
        self.t = max(self.t, due)
        if not future.done():  # a cancelled command no longer waits
            future.set_result(None)

    def jump(self, seconds: float) -> None:
        """Let ``seconds`` pass without anybody waking up yet, as when the machine is busy."""
        self.t += seconds

    async def advance(self, seconds: float) -> None:
        """Let ``seconds`` pass, waking every sleeper at its own time on the way."""
        target = self.t + seconds
        await _settle()
        while self._sleepers and self._sleepers[0][0] <= target:
            self._wake_next()
            await _settle()
        self.t = target

    async def run(self, command: Awaitable[_T]) -> _T:
        """Run ``command`` to its end, moving time just as far as it needs."""
        task = asyncio.ensure_future(command)
        await _settle()
        while not task.done():
            assert self._sleepers, "the command waits for something other than the clock"
            self._wake_next()
            await _settle()
        return await task


# -- devices ------------------------------------------------------------------------


class _Options(SimOptions):
    """SimOptions that also accept the mixins' tunables."""

    model_config = ConfigDict(extra="allow")


class _Mover(SimLabwareTransport, SimDevice):
    """Test plate mover."""

    driver = "test.mover"
    Options = _Options


class _Door(SimDoorControl, SimDevice):
    """Test door."""

    driver = "test.door"
    Options = _Options


class _Sealer(SimPlateSealing, SimDevice):
    """Test sealer."""

    driver = "test.sealer"
    Options = _Options


class _Peeler(SimPlatePeeling, SimDevice):
    """Test peeler."""

    driver = "test.peeler"
    Options = _Options


class _Scanner(SimBarcodeReading, SimDevice):
    """Test barcode reader."""

    driver = "test.scanner"
    Options = _Options


class _PhMeter(SimPhSensing, SimDevice):
    """Test pH meter."""

    driver = "test.ph_meter"
    Options = _Options


class _CondMeter(SimConductivitySensing, SimDevice):
    """Test conductivity meter."""

    driver = "test.conductivity_meter"
    Options = _Options


class _Workcell(
    SimLabwareTransport,
    SimDoorControl,
    SimPlateSealing,
    SimPlatePeeling,
    SimBarcodeReading,
    SimPhSensing,
    SimConductivitySensing,
    SimDevice,
):
    """Every mixin of the group in one device."""

    driver = "test.workcell"
    Options = _Options


class _WorkcellReversed(
    SimConductivitySensing,
    SimPhSensing,
    SimBarcodeReading,
    SimPlatePeeling,
    SimPlateSealing,
    SimDoorControl,
    SimLabwareTransport,
    SimDevice,
):
    """The same, with the bases the other way round."""

    driver = "test.workcell_reversed"
    Options = _Options


class _Bare(SimDevice):
    """A simulated device without any capability."""

    driver = "test.bare"


def _on_clock(device: _D, clock: SimClock) -> _D:
    """Restart the device's models on ``clock``, as SimDevice.setup starts them at construction."""
    assert isinstance(device, SimDevice)
    device.clock = clock
    device.rng = random.Random(getattr(device.options, "seed", None))
    for klass in reversed(type(device).__mro__):
        init = vars(klass).get("sim_init")
        if init is not None:
            init(device)
    return device


async def _make(cls: type[_D], late: float = 0.0, **options: Any) -> tuple[_D, _JumpClock]:
    """A connected device whose models run on a jump clock (returned as well)."""
    clock = _JumpClock(late)
    device = _on_clock(cls("dev", options={"time_scale": 10_000, "seed": 7, **options}), clock)
    await device.connect()
    return device, clock


async def _make_stepped(cls: type[_D], **options: Any) -> tuple[_D, _SteppedClock]:
    """A connected device whose models run on a stepped clock (returned as well)."""
    clock = _SteppedClock()
    device = _on_clock(cls("dev", options={"time_scale": 10_000, "seed": 7, **options}), clock)
    await device.connect()
    return device, clock


def _start(command: Awaitable[_T]) -> asyncio.Task[_T]:
    return asyncio.ensure_future(command)


def _now(device: object, name: str) -> Any:
    """A state attribute as it is now: a type checker takes what an earlier assert found to hold still."""
    return getattr(device, name)


# -- conformance and completeness ------------------------------------------------

_MOVER_EXERCISE: dict[str, dict[str, Any]] = {
    "pick_up_labware": {"source": "hotel_1_shelf_2", "labware_type": "plate_96"},
    "place_labware": {"destination": "reader_tray"},
    "move_to_safe_position": {},
    # Last, and from a nest back into the same nest: the kit starts each long-running command a
    # second time to cancel it part-way, wherever that leaves the plate.
    "move_labware": {"source": "hotel_1_shelf_1", "destination": "hotel_1_shelf_1"},
}
_DOOR_EXERCISE: dict[str, dict[str, Any]] = {
    "open_door": {},
    "close_door": {},
    "lock_door": {},
    "unlock_door": {},
}
_SEALER_EXERCISE: dict[str, dict[str, Any]] = {"seal_plate": {"temperature_c": 165, "duration_s": 2}}
_PEELER_EXERCISE: dict[str, dict[str, Any]] = {"peel_plate": {"adhesion_time_s": 2}}
_SCANNER_EXERCISE: dict[str, dict[str, Any]] = {"read_barcode": {"timeout_s": 2}}
_PH_EXERCISE: dict[str, dict[str, Any]] = {
    "read_ph": {},
    "calibrate_ph": {"buffer_ph": 7.0, "point_index": 1},
}
_COND_EXERCISE: dict[str, dict[str, Any]] = {
    "read_conductivity": {},
    "calibrate_conductivity": {"standard_ms_cm": 1.413},
}

# The time scales are slow enough for the kit's cancellation, 10 ms of real time into the second
# run, to find the cancellable commands still running (a move, a calibration point).
_CASES: list[tuple[type[Device], type, dict[str, Any], dict[str, dict[str, Any]]]] = [
    (_Mover, LabwareTransport, {"time_scale": 200}, _MOVER_EXERCISE),
    (_Door, DoorControl, {"time_scale": 1000}, _DOOR_EXERCISE),
    (_Sealer, PlateSealing, {"time_scale": 10_000}, _SEALER_EXERCISE),
    (_Peeler, PlatePeeling, {"time_scale": 1000}, _PEELER_EXERCISE),
    (_Scanner, BarcodeReading, {"time_scale": 100}, _SCANNER_EXERCISE),
    (_PhMeter, PhSensing, {"time_scale": 100}, _PH_EXERCISE),
    (
        _CondMeter,
        ConductivitySensing,
        {"time_scale": 100, "conductivity_response_tau_s": 1.0},
        _COND_EXERCISE,
    ),
]
_IDS = [case[0].__name__ for case in _CASES]


@pytest.mark.parametrize(("cls", "capability", "options", "exercise"), _CASES, ids=_IDS)
async def test_conformance(
    cls: type[Device], capability: type, options: dict[str, Any], exercise: dict[str, dict[str, Any]]
) -> None:
    report = await check_driver(cls, exercise=exercise, options={"seed": 3, **options})
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()
    # A second pick finds the gripper full, a second place finds it empty: both are refused, so
    # the kit cannot cancel them.  Their cancellation is tested directly below.
    refused = ["pick_up_labware", "place_labware"] if cls is _Mover else []
    assert report.not_cancelled == refused, report.summary()


@pytest.mark.parametrize("cls", [_Workcell, _WorkcellReversed], ids=lambda cls: cls.__name__)
async def test_all_mixins_in_one_device_conform(cls: type[Device]) -> None:
    exercise = {
        **_DOOR_EXERCISE,
        **_SEALER_EXERCISE,
        **_PEELER_EXERCISE,
        **_SCANNER_EXERCISE,
        **_PH_EXERCISE,
        **_COND_EXERCISE,
        **_MOVER_EXERCISE,
    }
    report = await check_driver(cls, exercise=exercise, options={"seed": 3, "time_scale": 5000})
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()
    interface = class_interface(cls)
    for capability in (case[1] for case in _CASES):
        spec = capability_spec(capability)
        assert set(spec.commands) <= set(interface.commands)
        assert set(spec.properties) <= set(interface.properties)


@pytest.mark.parametrize(("cls", "capability", "options", "exercise"), _CASES, ids=_IDS)
def test_every_member_is_implemented(
    cls: type[Device], capability: type, options: object, exercise: object
) -> None:
    spec = capability_spec(capability)
    interface = class_interface(cls)
    assert set(spec.commands) <= set(interface.commands)
    assert set(spec.properties) <= set(interface.properties)


_WORDS: dict[type, str] = {
    _Mover: "transport",
    _Door: "door",
    _Sealer: "sealer",
    _Peeler: "peeler",
    _Scanner: "barcode",
    _PhMeter: "ph",
    _CondMeter: "cond",
}


@pytest.mark.parametrize(("cls", "capability", "options", "exercise"), _CASES, ids=_IDS)
def test_state_and_helpers_carry_the_mixins_own_word(
    cls: type[Device], capability: type, options: object, exercise: object
) -> None:
    # One class with several mixins as bases has one namespace: a helper or a state attribute
    # that two mixins both define belongs to whichever comes first, and the other's model breaks.
    spec = capability_spec(capability)
    mixin = cls.__mro__[1]
    defined = {name for name in vars(mixin) if not (name.startswith("__") and name.endswith("__"))}
    state = set(vars(cls("dev"))) - set(vars(_Bare("dev")))
    own = (defined | state) - set(spec.commands) - set(spec.properties)
    own -= {"sim_init", "sim_stop", "sim_precheck", "sim_connect", "_abc_impl"}
    prefix = f"sim_{_WORDS[cls]}_"
    assert sorted(name for name in own if not name.lstrip("_").startswith(prefix)) == []
    assert own, "the mixin keeps its state somewhere"


@pytest.mark.parametrize("cls", [_Workcell, _WorkcellReversed], ids=lambda cls: cls.__name__)
async def test_every_model_works_the_same_next_to_all_the_others(cls: type[Any]) -> None:
    cell, clock = await _make(cls, ph_noise=0.0)

    async def took(command: Awaitable[Any]) -> float:
        start = clock.t
        await command
        return clock.t - start

    assert await took(cell.move_labware("hotel_1_shelf_1", "reader_tray")) == pytest.approx(9.0)
    assert cell.sim_transport_occupied == {"hotel_1_shelf_2", "reader_tray"}
    assert await took(cell.open_door()) == pytest.approx(3.0, abs=0.01)
    assert await cell.door_state() == "open"
    heat_up = 60.0 * math.log((170.0 - 22.0) / 2.0)
    assert await took(cell.seal_plate()) == pytest.approx(heat_up + 10.0, abs=0.01)
    assert await cell.seals_remaining_count() == 499
    assert await took(cell.peel_plate()) == pytest.approx(12.5)
    assert await cell.peel_tape_remaining_pct() == 99.75
    assert cell.sim_peeler_seal_on is False
    assert (await cell.read_barcode())["barcode"] == cell.sim_barcode_in_view
    cell.sim_ph_liquid = 4.0
    assert await took(cell.read_ph()) == pytest.approx(6.0 * math.log(3.0 / 0.005), abs=0.01)
    cell.sim_cond_liquid_ms_cm = 12.88
    settle = 4.0 * math.log((12.88 - 0.5) / (0.002 * 12.88))
    assert await took(cell.read_conductivity()) == pytest.approx(settle, abs=0.01)
    # A stop is every model's own stop, and no model's stop is another's.
    sealing = _start(cell.seal_plate(duration_s=30))
    await asyncio.sleep(0)
    await cell.stop()
    with pytest.raises(CommandStoppedError, match="sealing cycle was stopped"):
        await sealing
    assert cell.sim_peeler_jammed is False  # the peeler was idle: nothing of its own was halted
    assert cell.sim_sealer_setpoint_c is None


# -- generic twins of real drivers -------------------------------------------------

_NESTS = ["stacker_in", "stacker_out", "reader_tray"]
_DoorState = Literal["open", "closed", "locked", "moving", "unknown"]


class _RealArm(LabwareTransport, DoorControl, Device):
    """A plate arm behind a safety door, as the driver of a real one declares it (never connected)."""

    driver = "test.real_arm"
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "move_labware": {
            "source": {"allowed": _NESTS},
            "destination": {"allowed": _NESTS},
            "labware_type": {"allowed": ["sbs_plate", "sbs_lidded"]},
        },
    }

    async def stop(self) -> None: ...

    async def move_labware(self, source: str, destination: str, labware_type: str | None = None) -> None: ...

    async def stop_transport(self) -> None: ...

    async def locations(self) -> list[str]:
        return list(_NESTS)

    async def holding_labware(self) -> bool:
        return False

    async def open_door(self) -> None: ...

    async def close_door(self) -> None: ...

    async def door_state(self) -> _DoorState:
        return "unknown"


class _RealTapeStation(PlateSealing, PlatePeeling, Device):
    """An adhesive sealer and peeler in one, as the driver of a real one declares it (never connected)."""

    driver = "test.real_tape_station"
    unsupported_params: ClassVar[Mapping[str, Sequence[str]]] = {"seal_plate": ["temperature_c"]}
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "seal_plate": {"duration_s": {"min": 3, "max": 10}},
        "peel_plate": {"adhesion_time_s": {"allowed": [1.0, 5.0]}},
    }

    async def stop(self) -> None: ...

    async def seal_plate(
        self, temperature_c: float | None = None, duration_s: float | None = None
    ) -> None: ...

    async def peel_plate(self, adhesion_time_s: float | None = None) -> None: ...


def _twin_of(driver: type[Device]) -> type[SimDevice]:
    twin, missing = build_twin(driver, registry=Registry(load_entry_points=False))
    assert missing == []
    return twin


async def test_a_twin_of_an_arm_knows_the_locations_its_driver_allows() -> None:
    twin: Any
    twin, clock = await _make(_twin_of(_RealArm))
    assert sorted(twin.commands) == ["close_door", "move_labware", "open_door", "stop_transport"]
    assert await twin.read("locations") == _NESTS
    # The twin cannot know what stands at the real arm's nests: it has no sensors and takes the
    # labware to be where a move is told to find it.
    assert twin.sim_transport_sensors is False
    await twin.invoke("move_labware", {"source": "stacker_in", "destination": "reader_tray"})
    assert clock.t == pytest.approx(9.0)
    assert twin.sim_transport_occupied == {"reader_tray"}
    await twin.invoke(
        "move_labware", {"source": "reader_tray", "destination": "stacker_out", "labware_type": "sbs_lidded"}
    )
    assert twin.sim_transport_occupied == {"stacker_out"}
    with pytest.raises(InvalidParametersError):
        await twin.invoke("move_labware", {"source": "hotel_1_shelf_1", "destination": "reader_tray"})
    await twin.invoke("open_door", {})
    assert await twin.read("door_state") == "open"


async def test_a_twin_of_an_adhesive_sealer_has_no_hot_head_and_keeps_inside_its_limits() -> None:
    twin: Any
    twin, clock = await _make(_twin_of(_RealTapeStation))
    await twin.invoke("seal_plate", {})
    # Nothing to heat, and the default pressing time (2 s) brought up to the driver's minimum.
    assert clock.t == pytest.approx(4.0 + 3.0 + 4.0)
    assert twin.sim_sealer_setpoint_c is None
    assert twin.sim_sealer_head_temperature_c() == pytest.approx(22.0)
    start = clock.t
    await twin.invoke("peel_plate", {})
    # The default adhesion time (2.5 s) is not a setting of this peeler: the nearest one is used.
    assert clock.t - start == pytest.approx(4.0 + 1.0 + 2.0 + 4.0)


@pytest.mark.parametrize(
    ("driver", "exercise"),
    [
        (
            _RealArm,
            {
                "move_labware": {"source": "stacker_in", "destination": "reader_tray"},
                "open_door": {},
                "close_door": {},
            },
        ),
        (_RealTapeStation, {"seal_plate": {"duration_s": 4}, "peel_plate": {"adhesion_time_s": 5.0}}),
    ],
    ids=["arm", "tape_station"],
)
async def test_twins_conform(driver: type[Device], exercise: dict[str, dict[str, Any]]) -> None:
    report = await check_driver(_twin_of(driver), exercise=exercise, options={"seed": 3, "time_scale": 2000})
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()


# -- labware transport ----------------------------------------------------------


async def test_move_takes_its_time_and_moves_the_labware() -> None:
    mover, clock = await _make(_Mover)
    assert await mover.read("locations") == [
        "hotel_1_shelf_1",
        "hotel_1_shelf_2",
        "hotel_1_shelf_3",
        "hotel_1_shelf_4",
        "reader_tray",
        "sealer_stage",
        "peeler_stage",
        "shaker_nest",
    ]
    assert await mover.read("holding_labware") is False
    await mover.invoke("move_labware", {"source": "hotel_1_shelf_1", "destination": "reader_tray"})
    assert clock.t == pytest.approx(2 * 3.0 + 2 * 1.5)  # two travels, a grip and a release
    assert mover.sim_transport_occupied == {"hotel_1_shelf_2", "reader_tray"}
    assert mover.sim_transport_arm == "reader_tray"
    assert await mover.read("holding_labware") is False
    await mover.invoke("move_to_safe_position", {})
    assert mover.sim_transport_arm == "safe"
    t = clock.t
    await mover.invoke("move_to_safe_position", {})  # already there: nothing moves
    assert clock.t == t


async def test_pick_and_place_hold_the_labware_in_between() -> None:
    mover, _ = await _make(_Mover)
    await mover.invoke("pick_up_labware", {"source": "hotel_1_shelf_2", "labware_type": "plate_384"})
    assert await mover.read("holding_labware") is True
    assert "hotel_1_shelf_2" not in mover.sim_transport_occupied
    with pytest.raises(InterlockError, match="already holds"):
        await mover.precheck("pick_up_labware", {"source": "hotel_1_shelf_1"})
    with pytest.raises(InterlockError, match="already holds"):
        await mover.move_labware("hotel_1_shelf_1", "shaker_nest")
    await mover.invoke("move_to_safe_position", {})  # drawing back does not let go
    assert await mover.read("holding_labware") is True
    await mover.invoke("place_labware", {"destination": "shaker_nest"})
    assert await mover.read("holding_labware") is False
    assert "shaker_nest" in mover.sim_transport_occupied
    with pytest.raises(InterlockError, match="holds nothing"):
        await mover.place_labware("hotel_1_shelf_3")
    with pytest.raises(InterlockError, match="holds nothing"):
        await mover.precheck("place_labware", {"destination": "hotel_1_shelf_3"})


async def test_transport_refusals() -> None:
    mover, clock = await _make(_Mover)
    with pytest.raises(InvalidParametersError, match="not a location"):
        await mover.precheck("move_labware", {"source": "garage", "destination": "reader_tray"})
    with pytest.raises(InvalidParametersError, match="not a location"):
        await mover.move_labware("hotel_1_shelf_1", "garage")
    with pytest.raises(InvalidParametersError, match="labware type"):
        await mover.pick_up_labware("hotel_1_shelf_1", labware_type="tube_rack")
    with pytest.raises(InterlockError, match="no labware"):
        await mover.move_labware("hotel_1_shelf_3", "reader_tray")
    with pytest.raises(InterlockError, match="no labware"):
        await mover.precheck("pick_up_labware", {"source": "reader_tray"})
    with pytest.raises(InterlockError, match="already there"):
        await mover.precheck("move_labware", {"source": "hotel_1_shelf_1", "destination": "hotel_1_shelf_2"})
    await mover.precheck("stop_transport", {})  # stop commands are never refused
    await mover.precheck("move_to_safe_position", {})
    assert clock.t == 0.0  # nothing moved
    assert mover.sim_transport_occupied == {"hotel_1_shelf_1", "hotel_1_shelf_2"}
    assert mover.sim_transport_arm == "safe"


async def test_d3_the_nest_sensors_are_a_property_and_the_refusals_name_it() -> None:
    """A caller sees where labware stands before it moves anything, instead of guessing move by move."""
    mover, _ = await _make(_Mover)
    assert await mover.read("occupied_locations") == ["hotel_1_shelf_1", "hotel_1_shelf_2"]
    await mover.invoke("move_labware", {"source": "hotel_1_shelf_1", "destination": "reader_tray"})
    assert await mover.read("occupied_locations") == ["hotel_1_shelf_2", "reader_tray"]
    with pytest.raises(InterlockError, match="no labware") as info:
        await mover.precheck("move_labware", {"source": "hotel_1_shelf_1", "destination": "shaker_nest"})
    assert info.value.hint and "occupied_locations" in info.value.hint
    with pytest.raises(InterlockError, match="already there") as info:
        await mover.precheck("move_labware", {"source": "hotel_1_shelf_2", "destination": "reader_tray"})
    assert info.value.hint and "occupied_locations" in info.value.hint
    await mover.invoke("pick_up_labware", {"source": "hotel_1_shelf_2"})
    assert await mover.read("occupied_locations") == ["reader_tray"]  # the plate is in the gripper
    blind, _ = await _make(_Mover, transport_locations=["a", "b"], transport_labware_types=["rack"])
    assert await blind.read("occupied_locations") is None  # no sensors: it cannot tell
    assert "occupied_locations" in capability_spec(LabwareTransport).properties


async def test_d10_the_arm_publishes_the_labware_types_it_was_taught() -> None:
    from labmux.sim.instruments import SimRobotArm

    arm, _ = await _make(SimRobotArm)
    taught = ["plate_96", "plate_384", "deep_well_96", "plate_96_lidded"]
    assert await arm.read("gripper_labware_types") == taught
    for command in ("move_labware", "pick_up_labware"):
        node = arm.commands[command].params["properties"]["labware_type"]
        # In describe_device, before any call: the string branch lists the taught kinds.
        assert [branch.get("enum") for branch in node["anyOf"] if branch.get("type") == "string"] == [taught]
    other, _ = await _make(_Mover, transport_locations=["a", "b"], transport_labware_types=["rack"])
    assert await other.read("gripper_labware_types") == ["rack"]


async def test_an_occupied_destination_refuses_a_place_and_the_labware_stays_in_the_gripper() -> None:
    mover, _ = await _make(_Mover)
    await mover.pick_up_labware("hotel_1_shelf_1")
    with pytest.raises(InterlockError, match="already there"):
        await mover.place_labware("hotel_1_shelf_2")
    assert await mover.holding_labware() is True
    await mover.place_labware("hotel_1_shelf_1")  # back where it came from
    assert mover.sim_transport_occupied == {"hotel_1_shelf_1", "hotel_1_shelf_2"}


async def test_an_arm_without_nest_sensors_cannot_refuse_an_empty_source() -> None:
    mover, _ = await _make(_Mover, transport_locations=["a", "b"], transport_labware_types=["rack"])
    assert mover.sim_transport_sensors is False
    assert await mover.locations() == ["a", "b"]
    await mover.move_labware("a", "b", labware_type="rack")
    assert mover.sim_transport_occupied == {"b"}
    with pytest.raises(InvalidParametersError, match="labware type"):
        await mover.move_labware("b", "a", labware_type="plate_96")
    sensing, _ = await _make(_Mover, transport_locations=["a", "b"], transport_occupied=["a"])
    assert sensing.sim_transport_sensors is True
    with pytest.raises(InterlockError, match="no labware"):
        await sensing.move_labware("b", "a")


async def test_grip_on_nothing_is_an_error_not_a_move() -> None:
    mover, _ = await _make(_Mover)
    mover.sim_transport_grip_fails = True
    with pytest.raises(DeviceError, match="closed on nothing"):
        await mover.move_labware("hotel_1_shelf_1", "reader_tray")
    assert mover.sim_transport_occupied == {"hotel_1_shelf_1", "hotel_1_shelf_2"}
    assert await mover.holding_labware() is False
    assert mover.sim_transport_moving is False


async def test_cancelling_a_move_after_the_grip_leaves_the_labware_in_the_gripper() -> None:
    mover, clock = await _make_stepped(_Mover)
    task = _start(mover.move_labware("hotel_1_shelf_1", "reader_tray"))
    await clock.advance(3.5)  # the arm has reached in; the gripper is not closed yet
    assert mover.sim_transport_arm == "hotel_1_shelf_1"
    assert await mover.holding_labware() is False
    await clock.advance(0.5)  # 4.0 s: gripped at 3.75 s, drawing back
    assert await mover.holding_labware() is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await mover.holding_labware() is True  # the gripper did not open
    assert _now(mover, "sim_transport_arm") is None  # halted between points
    assert mover.sim_transport_moving is False
    assert mover.sim_transport_occupied == {"hotel_1_shelf_2"}
    await clock.run(mover.move_to_safe_position())
    assert mover.sim_transport_arm == "safe"
    assert await mover.holding_labware() is True
    await clock.run(mover.place_labware("hotel_1_shelf_1"))
    assert mover.sim_transport_occupied == {"hotel_1_shelf_1", "hotel_1_shelf_2"}


@pytest.mark.parametrize("command", ["pick_up_labware", "place_labware", "move_to_safe_position"])
async def test_cancelling_a_pick_a_place_or_a_retreat_halts_the_arm(command: str) -> None:
    mover, clock = await _make_stepped(_Mover)
    if command != "pick_up_labware":
        await clock.run(mover.pick_up_labware("hotel_1_shelf_1"))
    holding = await mover.holding_labware()
    params = {
        "pick_up_labware": {"source": "hotel_1_shelf_2"},
        "place_labware": {"destination": "reader_tray"},
        "move_to_safe_position": {},
    }[command]
    task = _start(mover.invoke(command, params))
    await clock.advance(1.0)  # on its way
    assert mover.sim_transport_moving is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _now(mover, "sim_transport_moving") is False
    assert mover.sim_transport_arm is None
    assert await mover.holding_labware() is holding  # the gripper neither opened nor closed
    assert "reader_tray" not in mover.sim_transport_occupied


@pytest.mark.parametrize("how", ["stop_transport", "stop"])
async def test_a_stop_ends_the_running_move_and_never_opens_the_gripper(how: str) -> None:
    mover, clock = await _make_stepped(_Mover)
    task = _start(mover.move_labware("hotel_1_shelf_1", "reader_tray"))
    await clock.advance(5.0)  # gripped at 3.75 s; the arm carries the plate to the reader
    for _ in range(2):  # a stop is idempotent
        if how == "stop":
            await mover.stop()
        else:
            await mover.invoke("stop_transport", {})
    assert mover.sim_transport_arm is None
    assert mover.sim_transport_moving is False
    assert not task.done()
    await clock.advance(0.25)  # the command notices within a quarter of a second
    with pytest.raises(
        CommandStoppedError, match="transfer was stopped while .*; the gripper holds labware"
    ) as caught:
        await task
    assert caught.value.code == "stopped"
    assert await mover.holding_labware() is True
    assert "reader_tray" not in mover.sim_transport_occupied  # never claimed as delivered
    assert clock.t == pytest.approx(5.25)
    await mover.stop()  # and again when idle


async def test_labware_lost_on_the_way_is_an_error_not_a_delivery() -> None:
    mover, clock = await _make_stepped(_Mover)
    task = _start(mover.move_labware("hotel_1_shelf_1", "reader_tray"))
    await clock.advance(5.0)
    mover.sim_transport_holding = False  # the plate slips out of the gripper
    await clock.advance(0.25)
    with pytest.raises(DeviceError, match="lost on the way"):
        await task
    assert mover.sim_transport_occupied == {"hotel_1_shelf_2"}  # at neither end
    assert mover.sim_transport_moving is False
    assert mover.sim_transport_arm is None


# -- door ---------------------------------------------------------------------------


async def test_door_moves_over_time_and_is_idempotent() -> None:
    door, clock = await _make(_Door, door_travel_s=4.0)
    assert await door.read("door_state") == "closed"
    await door.invoke("open_door", {})
    assert clock.t == pytest.approx(4.0, abs=0.01)
    assert await door.read("door_state") == "open"
    await door.invoke("open_door", {})  # already open: nothing moves
    assert clock.t == pytest.approx(4.0, abs=0.01)
    await door.invoke("close_door", {})
    assert clock.t == pytest.approx(8.0, abs=0.02)
    assert await door.read("door_state") == "closed"
    await door.invoke("close_door", {})
    assert clock.t == pytest.approx(8.0, abs=0.02)


async def test_door_reports_moving_exactly_while_it_moves() -> None:
    door, clock = await _make_stepped(_Door)
    task = _start(door.open_door())
    await clock.advance(2.9)
    assert await door.door_state() == "moving"
    assert not task.done()
    with pytest.raises(InterlockError, match="only a closed door"):
        await door.precheck("lock_door", {})
    await clock.advance(0.2)
    assert await door.door_state() == "open"
    await task


async def test_a_second_open_while_the_door_opens_waits_for_the_same_move() -> None:
    door, clock = await _make_stepped(_Door)
    first = _start(door.open_door())
    await clock.advance(1.0)
    second = _start(door.open_door())
    await clock.advance(2.1)  # the move that began at 0 s ends at 3 s; it does not start over
    assert await door.door_state() == "open"
    await first
    await second
    # Towards the other end, it is a new move: the one under way is abandoned and its command fails.
    closing = _start(door.close_door())
    await clock.advance(1.0)
    reopening = _start(door.open_door())
    await clock.advance(3.1)
    with pytest.raises(CommandStoppedError, match="stopped before it was closed"):
        await closing
    await reopening
    assert await door.door_state() == "open"


async def test_lock_rules() -> None:
    door, clock = await _make(_Door)
    await door.invoke("lock_door", {})
    assert clock.t == pytest.approx(0.5)  # the bolt takes its time
    assert await door.read("door_state") == "locked"
    await door.invoke("lock_door", {})  # already locked: nothing changes
    assert clock.t == pytest.approx(0.5)
    with pytest.raises(InterlockError, match="locked"):
        await door.precheck("open_door", {})
    with pytest.raises(InterlockError, match="locked"):
        await door.open_door()
    await door.invoke("close_door", {})  # a locked door is closed: nothing moves
    assert await door.read("door_state") == "locked"
    await door.invoke("unlock_door", {})
    assert await door.read("door_state") == "closed"  # unlocking does not open
    await door.invoke("unlock_door", {})
    await door.open_door()
    with pytest.raises(InterlockError, match="only a closed door"):
        await door.lock_door()
    door.sim_door_position = "unknown"
    with pytest.raises(InterlockError, match="unknown"):
        await door.precheck("lock_door", {})


async def test_the_lock_holds_even_when_the_end_switches_lose_the_door() -> None:
    door, _ = await _make(_Door)
    await door.lock_door()
    door.sim_door_position = "unknown"  # a failed end switch; the bolt is still in
    assert await door.door_state() == "unknown"
    with pytest.raises(InterlockError, match="locked"):
        await door.open_door()
    with pytest.raises(InterlockError, match="locked"):
        await door.precheck("open_door", {})
    assert door.sim_door_locked is True
    assert door.sim_door_moving_to is None


async def test_door_stays_shut_while_the_process_behind_it_runs() -> None:
    door, _ = await _make(_Door)
    await door.lock_door()
    door.sim_door_process = "the rotor is turning"
    with pytest.raises(InterlockError, match="rotor"):
        await door.unlock_door()
    with pytest.raises(InterlockError, match="rotor"):
        await door.precheck("open_door", {})
    door.sim_door_process = None
    await door.unlock_door()
    await door.open_door()
    door.sim_door_process = "a measurement"
    await door.close_door()  # closing has no such guard
    assert await door.door_state() == "closed"
    with pytest.raises(InterlockError, match="measurement") as refused:
        await door.open_door()
    assert refused.value.hint == "Wait for the process to finish, or stop it, then try again."
    # The instrument that runs the process can name the command that ends it.
    door.sim_door_process_hint = "Wait for the measurement, or end it with stop_measurement."
    with pytest.raises(InterlockError, match="measurement") as refused:
        await door.precheck("open_door", {})
    assert refused.value.hint == "Wait for the measurement, or end it with stop_measurement."


async def test_the_door_state_can_be_asked_without_moving_the_model() -> None:
    door, clock = await _make(_Door, door_travel_s=4.0)
    task = _start(door.open_door())
    await asyncio.sleep(0)
    assert door.sim_door_state() == "moving"
    clock.t += 5.0  # the move has ended; nobody has looked yet
    assert door.sim_door_state() == "open"
    assert door.sim_door_moving_to == "open" and door.sim_door_position == "closed"  # nothing moved on
    assert await door.door_state() == "open"
    await task


async def test_stopping_a_moving_door_halts_it_without_opening_or_unlocking() -> None:
    door, clock = await _make_stepped(_Door)
    task = _start(door.open_door())
    await clock.advance(1.0)
    await door.stop()
    await door.stop()
    assert await door.door_state() == "unknown"  # between the end switches
    await clock.advance(0.25)  # the command notices within a quarter of a second
    with pytest.raises(CommandStoppedError, match="door_state now reads 'unknown'") as caught:
        await task
    assert caught.value.code == "stopped"
    assert await door.door_state() == "unknown"
    await clock.run(door.close_door())  # from unknown, a full travel shuts it
    assert await door.door_state() == "closed"


async def test_a_stop_after_the_door_has_arrived_does_not_fail_the_move() -> None:
    door, clock = await _make_stepped(_Door)
    task = _start(door.open_door())
    await clock.advance(2.9)
    clock.jump(0.2)  # the door has arrived; the command, waiting for a late timer, has not looked yet
    await door.stop()
    assert await door.door_state() == "open"
    assert not task.done()
    await clock.advance(0.0)
    await task  # the door is where it was sent: that is not a failure


async def test_cancelling_a_door_move_leaves_it_unknown() -> None:
    door, clock = await _make_stepped(_Door)
    task = _start(door.open_door())
    await clock.advance(1.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await door.door_state() == "unknown"
    assert door.sim_door_moving_to is None


async def test_a_stop_never_ends_with_a_door_unlocked_that_was_locked() -> None:
    door, clock = await _make_stepped(_Door)
    await clock.run(door.lock_door())
    task = _start(door.unlock_door())
    await clock.advance(0.2)  # the bolt is on its way out
    await door.stop()
    await clock.advance(1.0)
    with pytest.raises(CommandStoppedError, match="lock was stopped"):
        await task
    assert await door.door_state() == "locked"
    await clock.run(door.unlock_door())
    assert await door.door_state() == "closed"
    task = _start(door.lock_door())
    await clock.advance(0.2)
    await door.stop()
    await clock.advance(1.0)
    with pytest.raises(CommandStoppedError, match="lock was stopped"):
        await task
    assert await door.door_state() == "closed"  # as it was: not locked


@pytest.mark.parametrize("command", ["lock_door", "unlock_door"])
async def test_a_stop_after_the_bolt_has_arrived_does_not_fail_the_lock(command: str) -> None:
    door, clock = await _make_stepped(_Door)
    if command == "unlock_door":
        await clock.run(door.lock_door())
    task = _start(door.invoke(command, {}))
    await clock.advance(0.4)
    clock.jump(0.2)  # the bolt has arrived (0.5 s); the command, waiting for a late timer, has not looked
    await door.stop()
    await clock.advance(0.0)
    await task  # the lock moved as asked before the stop: that is not a stopped command
    assert door.sim_door_locked is (command == "lock_door")


async def test_the_door_precheck_changes_nothing() -> None:
    door, clock = await _make_stepped(_Door)
    task = _start(door.open_door())
    await clock.advance(1.0)
    clock.jump(5.0)  # the door has arrived; nobody has looked yet
    before = dict(vars(door))
    for command in ("open_door", "close_door", "lock_door", "unlock_door"):
        with contextlib.suppress(InterlockError):
            await door.precheck(command, {})
    assert {k: v for k, v in vars(door).items() if k.startswith("sim_")} == {
        k: v for k, v in before.items() if k.startswith("sim_")
    }
    assert door.sim_door_state() == "open"
    await clock.advance(0.0)
    await task


# -- sealing ------------------------------------------------------------------------


async def test_sealer_heats_up_first_then_cycles_quickly() -> None:
    sealer, clock = await _make(_Sealer)
    assert await sealer.read("seals_remaining_count") == 500
    await sealer.invoke("seal_plate", {})
    heat_up = 60.0 * math.log((170.0 - 22.0) / 2.0)  # first order, to within 2 degC
    assert clock.t == pytest.approx(heat_up + 2 * 4.0 + 2.0, abs=0.1)
    assert clock.t > 4 * 60  # minutes from cold
    assert sealer.sim_sealer_head_temperature_c() == pytest.approx(170.0, abs=2.0)
    assert await sealer.read("seals_remaining_count") == 499
    t = clock.t
    await sealer.invoke("seal_plate", {"temperature_c": 170, "duration_s": 3})
    assert clock.t - t == pytest.approx(2 * 4.0 + 3.0, abs=0.1)  # the head stayed hot
    assert sealer.sim_sealer_cycles == 2
    assert sealer.sim_sealer_head_down is False


async def test_the_head_is_not_at_temperature_before_its_time() -> None:
    sealer, clock = await _make_stepped(_Sealer)
    task = _start(sealer.seal_plate())
    heat_up = 60.0 * math.log((170.0 - 22.0) / 2.0)
    await clock.advance(60.0)  # one time constant: 63 % of the way
    assert sealer.sim_sealer_head_temperature_c() == pytest.approx(170.0 - 148.0 / math.e, abs=0.1)
    await clock.advance(heat_up - 60.0 + 3.9)  # the stage is still going in
    assert sealer.sim_sealer_head_down is False
    assert await sealer.seals_remaining_count() == 500
    await clock.advance(0.2)
    assert _now(sealer, "sim_sealer_head_down") is True
    assert sealer.sim_sealer_head_temperature_c() >= 168.0
    assert await sealer.seals_remaining_count() == 499  # used when it is pressed on
    await clock.advance(2.0)
    assert _now(sealer, "sim_sealer_head_down") is False
    assert sealer.sim_sealer_cycles == 0
    await clock.advance(4.0)
    await task
    assert _now(sealer, "sim_sealer_cycles") == 1


async def test_the_head_cools_slowly_and_only_by_itself() -> None:
    sealer, clock = await _make(_Sealer)
    await sealer.seal_plate()
    hot = sealer.sim_sealer_head_temperature_c()
    t = clock.t
    await sealer.seal_plate(temperature_c=150.0)  # cooler: nothing but the room cools the head
    cool_down = 900.0 * math.log((hot - 22.0) / (152.0 - 22.0))
    assert cool_down > 90.0
    assert clock.t - t == pytest.approx(cool_down + 10.0, abs=0.1)
    assert sealer.sim_sealer_head_temperature_c() == pytest.approx(150.5, abs=0.5)
    clock.advance(1000.0)
    assert sealer.sim_sealer_head_temperature_c() == 150.0  # the heater holds it there
    await sealer.stop()
    clock.advance(900.0)  # a quarter of an hour after the heater went off, the head is still hot
    assert sealer.sim_sealer_head_temperature_c() == pytest.approx(22.0 + 128.0 / math.e, abs=0.1)
    clock.advance(86400.0)
    assert sealer.sim_sealer_head_temperature_c() == pytest.approx(22.0, abs=0.01)


async def test_a_temperature_the_room_is_too_warm_for_does_not_wait_for_ever() -> None:
    sealer, clock = await _make(_Sealer, ambient_c=30.0)
    await sealer.seal_plate(temperature_c=20.0)
    assert clock.t == pytest.approx(10.0)
    assert sealer.sim_sealer_head_temperature_c() == pytest.approx(30.0)


async def test_sealer_refusals() -> None:
    sealer, clock = await _make(_Sealer)
    sealer.sim_sealer_plate_present = False
    with pytest.raises(InterlockError, match="empty"):
        await sealer.precheck("seal_plate", {})
    with pytest.raises(InterlockError, match="empty"):
        await sealer.seal_plate()
    sealer.sim_sealer_plate_present = True
    sealer.sim_sealer_seals_remaining = 0
    with pytest.raises(InterlockError, match="out of seal"):
        await sealer.precheck("seal_plate", {})
    with pytest.raises(InterlockError, match="out of seal"):
        await sealer.seal_plate()
    assert clock.t == 0.0
    assert sealer.sim_sealer_setpoint_c is None  # a refused cycle does not switch the heater on
    sealer.sim_sealer_seals_remaining = None  # unknown after a change of roll: not refused
    await sealer.seal_plate()
    assert await sealer.seals_remaining_count() is None


async def test_stop_lifts_the_head_and_switches_the_heat_off() -> None:
    sealer, clock = await _make_stepped(_Sealer)
    task = _start(sealer.seal_plate(duration_s=60))
    heat_up = 60.0 * math.log((170.0 - 22.0) / 2.0)
    await clock.advance(heat_up + 4.0 + 10.0)  # ten seconds into the pressing
    assert sealer.sim_sealer_head_down is True
    await sealer.stop()
    assert _now(sealer, "sim_sealer_head_down") is False
    assert sealer.sim_sealer_setpoint_c is None
    await clock.advance(1.0)  # the cycle notices within a second
    with pytest.raises(CommandStoppedError, match="stopped while the seal was pressed on") as caught:
        await task
    assert caught.value.code == "stopped"
    assert sealer.sim_sealer_cycles == 0
    assert await sealer.seals_remaining_count() == 499  # the pressed seal is used
    await sealer.stop()  # idempotent
    assert sealer.sim_sealer_head_down is False


async def test_stop_during_the_heat_up_ends_the_cycle_within_a_second() -> None:
    sealer, clock = await _make_stepped(_Sealer)
    task = _start(sealer.seal_plate())
    await clock.advance(30.0)
    await sealer.stop()
    await clock.advance(1.0)
    with pytest.raises(CommandStoppedError, match="stopped while the head heated up"):
        await task
    assert await sealer.seals_remaining_count() == 500
    assert sealer.sim_sealer_setpoint_c is None
    warm = sealer.sim_sealer_head_temperature_c()
    assert 60.0 < warm < 100.0  # where the heat-up had got to; it stays warm for a while
    await clock.run(sealer.seal_plate())  # and the next cycle heats again, from there
    assert sealer.sim_sealer_cycles == 1


# -- peeling ------------------------------------------------------------------------


async def test_peel_cycle_opens_the_plate_and_uses_tape() -> None:
    peeler, clock = await _make(_Peeler)
    await peeler.invoke("peel_plate", {"adhesion_time_s": 5})
    assert clock.t == pytest.approx(4.0 + 5.0 + 2.0 + 4.0)
    assert peeler.sim_peeler_seal_on is False
    assert await peeler.read("peel_tape_remaining_pct") == 99.75
    t = clock.t
    await peeler.invoke("peel_plate", {})  # a plate without a seal goes through and comes out open
    assert clock.t - t == pytest.approx(4.0 + 2.5 + 2.0 + 4.0)
    assert peeler.sim_peeler_cycles == 2


async def test_a_seal_that_stays_on_fails_the_peel() -> None:
    peeler, clock = await _make(_Peeler)
    peeler.sim_peeler_seal_sticks = True
    with pytest.raises(DeviceError, match="stayed on"):
        await peeler.peel_plate()
    assert clock.t == pytest.approx(12.5)  # found after the pull, reported with the plate back out
    assert peeler.sim_peeler_seal_on is True
    assert peeler.sim_peeler_busy is False
    assert peeler.sim_peeler_jammed is False


async def test_peeler_refusals() -> None:
    peeler, clock = await _make(_Peeler)
    peeler.sim_peeler_plate_present = False
    with pytest.raises(InterlockError, match="empty"):
        await peeler.precheck("peel_plate", {})
    with pytest.raises(InterlockError, match="empty"):
        await peeler.peel_plate()
    peeler.sim_peeler_plate_present = True
    peeler.sim_peeler_tape_pct = 0.1
    with pytest.raises(InterlockError, match="out of tape"):
        await peeler.peel_plate()
    peeler.sim_peeler_tape_pct = None
    assert await peeler.peel_tape_remaining_pct() is None
    peeler.sim_peeler_spool_full = True
    with pytest.raises(InterlockError, match="spool"):
        await peeler.peel_plate()
    assert clock.t == 0.0


async def test_the_last_peel_of_a_roll_still_runs() -> None:
    peeler, _ = await _make(_Peeler, peeler_tape_per_cycle_pct=25.0)
    for _ in range(4):
        peeler.sim_peeler_seal_on = True
        await peeler.peel_plate()
    assert await peeler.peel_tape_remaining_pct() == 0.0
    with pytest.raises(InterlockError, match="out of tape"):
        await peeler.precheck("peel_plate", {})


async def test_stop_mid_peel_leaves_the_plate_for_a_person() -> None:
    peeler, clock = await _make_stepped(_Peeler)
    await peeler.stop()  # idle: nothing to halt
    assert peeler.sim_peeler_jammed is False
    task = _start(peeler.peel_plate())
    await clock.advance(5.0)  # the tape is on the seal
    assert await peeler.peel_tape_remaining_pct() == 99.75
    await peeler.stop()
    await peeler.stop()
    await clock.advance(1.0)  # the cycle notices within a second
    with pytest.raises(
        CommandStoppedError, match="stopped with the tape pressed onto the seal; the plate is still inside"
    ) as caught:
        await task
    assert caught.value.code == "stopped"
    assert peeler.sim_peeler_seal_on is True
    with pytest.raises(InterlockError, match="person"):
        await peeler.precheck("peel_plate", {})
    with pytest.raises(InterlockError, match="person"):
        await peeler.peel_plate()
    peeler.sim_peeler_jammed = False  # a person cleared it
    await peeler.precheck("peel_plate", {})
    peeler.sim_peeler_jammed = True
    await peeler.disconnect()
    await peeler.connect()  # or took the plate out and switched the peeler on again
    await peeler.precheck("peel_plate", {})
    assert await peeler.peel_tape_remaining_pct() == 99.75  # the same roll is still in


async def test_peel_failures_are_seeded() -> None:
    outcomes = []
    for _ in range(2):
        peeler, _ = await _make(_Peeler, peeler_failure_rate=0.5, seed=11)
        run = []
        for _ in range(8):
            peeler.sim_peeler_seal_on = True
            try:
                await peeler.peel_plate()
                run.append(True)
            except DeviceError:
                run.append(False)
        outcomes.append(run)
    assert outcomes[0] == outcomes[1]
    assert True in outcomes[0] and False in outcomes[0]


# -- barcode ------------------------------------------------------------------------


async def test_barcode_read_returns_the_code_in_view() -> None:
    scanner, clock = await _make(_Scanner)
    assert await scanner.read("last_barcode") is None
    result = await scanner.invoke("read_barcode", {})
    assert result["barcode"].startswith("PLT") and len(result["barcode"]) == 9
    assert result["symbology"] == "code128"
    assert 0.1 <= clock.t <= 0.3
    assert await scanner.read("last_barcode") == result["barcode"]
    scanner.sim_barcode_in_view = "TUBE-0042"
    scanner.sim_barcode_symbology = "datamatrix"
    assert await scanner.read_barcode() == {"barcode": "TUBE-0042", "symbology": "datamatrix"}


@pytest.mark.parametrize("nothing", [None, ""])
async def test_barcode_timeout_never_returns_an_empty_or_an_earlier_code(nothing: str | None) -> None:
    scanner, clock = await _make(_Scanner)
    first = (await scanner.read_barcode())["barcode"]
    scanner.sim_barcode_in_view = nothing
    start = clock.t
    with pytest.raises(CommandTimeoutError, match="no barcode"):
        await scanner.read_barcode(timeout_s=2.0)
    assert clock.t - start == pytest.approx(2.0)
    assert await scanner.last_barcode() == first  # still the latest successful read


async def test_a_code_that_comes_into_view_during_the_scan_is_read() -> None:
    scanner, clock = await _make_stepped(_Scanner)
    scanner.sim_barcode_in_view = None
    task = _start(scanner.read_barcode(timeout_s=10.0))
    await clock.advance(2.0)
    assert not task.done()
    scanner.sim_barcode_in_view = "LATE-1"
    await clock.advance(0.31)  # one attempt takes 0.3 s at most
    assert task.done()
    assert (await task)["barcode"] == "LATE-1"


async def test_barcode_cancel_abandons_the_scan() -> None:
    scanner, clock = await _make_stepped(_Scanner)
    scanner.sim_barcode_in_view = None
    task = _start(scanner.read_barcode(timeout_s=60))
    await clock.advance(1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await scanner.last_barcode() is None


async def test_barcode_is_seeded() -> None:
    a, _ = await _make(_Scanner, seed=5)
    b, _ = await _make(_Scanner, seed=5)
    c, _ = await _make(_Scanner, seed=6)
    assert await a.read_barcode() == await b.read_barcode()
    assert a.sim_barcode_in_view != c.sim_barcode_in_view


# -- pH -----------------------------------------------------------------------------


async def test_the_liquid_starts_at_the_ambient_temperature() -> None:
    # A pH meter on a bench agrees with the thermometer next to it.
    meter, _ = await _make(_PhMeter, ph_noise=0.0)
    assert meter.sim_ph_temperature_c == 22.0
    assert (await meter.invoke("read_ph", {}))["temperature_c"] == pytest.approx(22.0, abs=0.3)
    warm, _ = await _make(_PhMeter, ph_noise=0.0, ambient_c=30.0)
    assert (await warm.invoke("read_ph", {}))["temperature_c"] == pytest.approx(30.0, abs=0.3)


async def test_ph_settles_after_a_change_of_liquid() -> None:
    # At 25 degC, where the Nernst slope is 59.16 mV per pH.
    meter, clock = await _make(_PhMeter, ph_noise=0.0, ambient_c=25.0)
    assert await meter.read("ph_stable") is True
    meter.sim_ph_liquid = 4.0
    assert meter.sim_ph_liquid == 4.0
    assert await meter.read("ph_stable") is False  # the change starts the settling curve now
    clock.advance(6.0)  # one time constant: 63 % of the way
    live = await meter.read("ph")
    assert live == pytest.approx(7 - 0.97 * (3 - 3 / math.e) - 8.0 / 59.16, abs=0.002)
    reading = await meter.invoke("read_ph", {})
    assert reading["is_stable"] is True
    assert clock.t == pytest.approx(6.0 * math.log(3.0 / 0.005), abs=0.01)
    # The uncalibrated meter takes the electrode (97 % slope, 8 mV offset) for an ideal one.
    assert reading["ph"] == pytest.approx(7 - 0.97 * 3 - 8.0 / 59.16, abs=0.01)
    assert reading["calibration_valid"] is False
    assert reading["temperature_c"] == pytest.approx(25.0, abs=0.3)


@pytest.mark.parametrize("look", [False, True], ids=["unwatched", "watched"])
async def test_the_electrode_settles_whether_or_not_anybody_reads_the_meter(look: bool) -> None:
    meter, clock = await _make(_PhMeter, ph_noise=0.0, ambient_c=25.0)
    meter.sim_ph_liquid = 4.0  # the electrode goes into pH 4 now
    if look:
        assert await meter.read("ph_stable") is False
        assert (await meter.read_ph(stable_only=False))["is_stable"] is False
    clock.advance(120.0)  # twenty time constants later
    assert await meter.read("ph_stable") is True
    assert await meter.read("ph") == 3.955
    t = clock.t
    assert (await meter.read_ph())["ph"] == 3.955
    assert clock.t == t  # settled long ago: nothing to wait for


async def test_reading_the_ph_meter_changes_no_later_reading() -> None:
    quiet, quiet_clock = await _make(_PhMeter, ph_noise=0.0)
    busy, busy_clock = await _make(_PhMeter, ph_noise=0.0)
    quiet.sim_ph_liquid = 9.18
    busy.sim_ph_liquid = 9.18
    for _ in range(7):
        busy_clock.advance(1.3)
        await busy.read("ph")
        await busy.read("ph_stable")
        await busy.read_ph(stable_only=False)
    quiet_clock.advance(7 * 1.3)
    assert busy_clock.t == pytest.approx(quiet_clock.t)
    assert await busy.read("ph") == await quiet.read("ph")
    assert await busy.read("ph_stable") is await quiet.read("ph_stable") is False
    assert (await busy.read_ph())["ph"] == (await quiet.read_ph())["ph"]
    assert busy_clock.t == pytest.approx(quiet_clock.t)


async def test_ph_unstable_reading_at_once_and_timeout() -> None:
    meter, clock = await _make(_PhMeter)
    meter.sim_ph_liquid = 10.0
    reading = await meter.read_ph(stable_only=False)
    assert reading["is_stable"] is False
    assert clock.t == 0.0
    with pytest.raises(CommandTimeoutError, match="did not settle"):
        await meter.read_ph(timeout_s=5.0)
    assert clock.t == pytest.approx(5.0)
    reading = await meter.read_ph(timeout_s=60.0)  # the electrode kept settling meanwhile
    assert reading["is_stable"] is True
    assert clock.t == pytest.approx(6.0 * math.log(3.0 / 0.005), abs=0.01)


async def test_ph_two_point_calibration_corrects_the_readings() -> None:
    meter, clock = await _make(_PhMeter, ph_noise=0.0)
    assert await meter.read("ph_offset_mv") is None
    first = await meter.invoke("calibrate_ph", {"buffer_ph": 7.0, "point_index": 1})
    assert clock.t == pytest.approx(5.0)  # the meter watches the signal before it accepts a point
    assert first["slope_pct"] is None  # one point does not determine a slope
    assert first["offset_mv"] == pytest.approx(8.0, abs=0.5)
    assert await meter.read("ph_slope_pct") is None
    assert await meter.read("ph_offset_mv") == first["offset_mv"]
    with pytest.raises(InvalidParametersError, match="next point"):
        await meter.precheck("calibrate_ph", {"buffer_ph": 4.0, "point_index": 3})
    with pytest.raises(InvalidParametersError, match="next point"):
        await meter.calibrate_ph(4.0, point_index=3)
    with pytest.raises(InvalidParametersError, match="within 1 pH"):
        await meter.calibrate_ph(7.4, point_index=2)
    assert meter.sim_ph_liquid == 7.0  # a refused point does not move the electrode
    second = await meter.invoke("calibrate_ph", {"buffer_ph": 4.0, "point_index": 2})
    assert clock.t == pytest.approx(5.0 + 6.0 * math.log(3.0 / 0.005), abs=0.01)  # it waited to settle
    assert second["slope_pct"] == pytest.approx(97.0, abs=0.5)
    assert await meter.read("ph_slope_pct") == second["slope_pct"]
    meter.sim_ph_liquid = 9.2
    reading = await meter.read_ph()
    assert reading["ph"] == pytest.approx(9.2, abs=0.02)
    assert reading["calibration_valid"] is True
    clock.advance(8 * 24 * 3600)
    assert (await meter.read_ph())["calibration_valid"] is False  # expired after a week
    again = await meter.calibrate_ph(7.0)  # point 1 starts a new calibration
    assert again["slope_pct"] is None
    assert len(meter.sim_ph_points) == 1


async def test_ph_readings_are_compensated_for_temperature() -> None:
    meter, _ = await _make(_PhMeter, ph_noise=0.0)
    await meter.calibrate_ph(7.0)
    await meter.calibrate_ph(4.0, point_index=2)
    meter.sim_ph_liquid = 9.0
    meter.sim_ph_temperature_c = 60.0  # the electrode gives 12 % more voltage per pH
    reading = await meter.read_ph()
    assert reading["ph"] == pytest.approx(9.0, abs=0.02)
    assert reading["temperature_c"] == pytest.approx(60.0, abs=0.3)
    meter.sim_ph_temperature_c = 140.0  # beyond the probe's range
    with pytest.raises(DeviceError, match="temperature probe"):
        await meter.read("ph")
    with pytest.raises(DeviceError, match="temperature probe"):
        await meter.calibrate_ph(9.0, point_index=3)
    assert len(meter.sim_ph_points) == 2


async def test_ph_bad_electrode_is_refused_and_nothing_stored() -> None:
    meter, _ = await _make(_PhMeter)
    await meter.calibrate_ph(7.0)
    stored = list(meter.sim_ph_points)
    calibrated_at = meter.sim_ph_calibrated_at
    meter.sim_ph_slope_pct = 70.0  # worn out
    with pytest.raises(DeviceError, match="out of specification"):
        await meter.calibrate_ph(4.0, point_index=2)
    assert meter.sim_ph_points == stored
    assert meter.sim_ph_calibrated_at == calibrated_at


async def test_a_wrong_buffer_makes_every_later_reading_wrong() -> None:
    meter, _ = await _make(_PhMeter, ph_noise=0.0)
    meter.sim_ph_buffer_as_stated = False  # the electrode stays where it is, whatever is stated
    meter.sim_ph_liquid = 6.6
    await meter.read_ph()
    calibration = await meter.calibrate_ph(7.0)  # "it is in pH 7" - it is not
    assert calibration["offset_mv"] == pytest.approx(8.0 + 0.97 * 59.16 * 0.4, abs=0.5)
    assert (await meter.read_ph())["ph"] == pytest.approx(7.0, abs=0.01)  # 0.4 too high from now on
    with pytest.raises(DeviceError, match="out of specification"):
        await meter.calibrate_ph(4.0)  # 2.6 pH off: no electrode has such an offset
    assert len(meter.sim_ph_points) == 1


async def test_ph_out_of_range_is_an_error_not_a_clipped_number() -> None:
    meter, clock = await _make(_PhMeter)
    meter.sim_ph_liquid = 20.0
    await meter.read_ph(stable_only=False)  # the electrode has not got there yet
    clock.advance(120)
    with pytest.raises(DeviceError, match="range"):
        await meter.read("ph")
    with pytest.raises(DeviceError, match="range"):
        await meter.read_ph()


async def test_a_sluggish_electrode_times_the_calibration_out_and_nothing_is_stored() -> None:
    meter, clock = await _make(_PhMeter, ph_response_tau_s=60.0)
    with pytest.raises(CommandTimeoutError, match="nothing was stored"):
        await meter.calibrate_ph(4.0)
    assert clock.t == pytest.approx(120.0)
    assert meter.sim_ph_points == []
    assert await meter.ph_offset_mv() is None


async def test_stop_abandons_a_ph_point_and_nothing_is_stored() -> None:
    meter, clock = await _make_stepped(_PhMeter)
    task = _start(meter.calibrate_ph(4.0))
    await clock.advance(10.0)
    await meter.stop()
    await meter.stop()
    await clock.advance(1.0)  # the command notices within a second
    with pytest.raises(CommandStoppedError, match="point was stopped after 1[01] s of measuring") as caught:
        await task
    assert caught.value.code == "stopped"
    assert clock.t == pytest.approx(11.0)
    assert meter.sim_ph_points == []
    assert await meter.ph_offset_mv() is None
    reading = _start(meter.read_ph())  # a stop does not interrupt a plain reading
    await clock.advance(5.0)
    await meter.stop()
    await clock.advance(60.0)
    assert (await reading)["is_stable"] is True


async def test_cancelling_a_ph_point_stores_nothing() -> None:
    meter, clock = await _make_stepped(_PhMeter)
    await clock.run(meter.calibrate_ph(7.0))
    stored = list(meter.sim_ph_points)
    task = _start(meter.calibrate_ph(4.0, point_index=2))
    await clock.advance(20.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert meter.sim_ph_points == stored
    assert await meter.ph_slope_pct() is None


async def test_ph_readings_are_seeded() -> None:
    a, _ = await _make(_PhMeter, seed=9)
    b, _ = await _make(_PhMeter, seed=9)
    first = [await a.ph() for _ in range(5)]
    assert first == [await b.ph() for _ in range(5)]
    assert len(set(first)) > 1  # noise is there
    assert await a.read_ph() == await b.read_ph()


# -- conductivity ---------------------------------------------------------------------


async def test_conductivity_settles_and_reads_off_until_calibrated() -> None:
    meter, clock = await _make(_CondMeter)
    assert await meter.read("cell_constant_per_cm") == 1.0
    meter.sim_cond_liquid_ms_cm = 12.88
    assert await meter.read("conductivity_stable") is False
    reading = await meter.invoke("read_conductivity", {})
    assert reading["is_stable"] is True
    band = 0.002 * 12.88
    assert clock.t == pytest.approx(4.0 * math.log((12.88 - 0.5) / band), abs=0.01)
    assert reading["conductivity_ms_cm"] == pytest.approx(12.88 / 1.03, rel=0.01)  # nominal constant
    assert reading["calibration_valid"] is False
    t = clock.t
    calibration = await meter.invoke("calibrate_conductivity", {"standard_ms_cm": 12.88})
    assert clock.t - t == pytest.approx(5.0)  # the meter watches the signal before it accepts it
    assert calibration["cell_constant_per_cm"] == pytest.approx(1.03, rel=0.005)
    assert await meter.read("cell_constant_per_cm") == calibration["cell_constant_per_cm"]
    meter.sim_cond_liquid_ms_cm = 1.413
    meter.sim_cond_temperature_c = 21.0  # compensated to 25 degC
    reading = await meter.read_conductivity()
    assert reading["conductivity_ms_cm"] == pytest.approx(1.413, rel=0.01)
    assert reading["temperature_c"] == pytest.approx(21.0, abs=0.3)
    assert reading["calibration_valid"] is True
    clock.advance(31 * 24 * 3600)
    assert (await meter.read_conductivity())["calibration_valid"] is False  # expired after 30 days


@pytest.mark.parametrize("look", [False, True], ids=["unwatched", "watched"])
async def test_the_probe_settles_whether_or_not_anybody_reads_the_meter(look: bool) -> None:
    meter, clock = await _make(_CondMeter)
    meter.sim_cond_liquid_ms_cm = 12.88  # the probe goes into the liquid now
    if look:
        assert await meter.read("conductivity_stable") is False
        assert (await meter.read_conductivity(stable_only=False))["is_stable"] is False
    clock.advance(120.0)  # thirty time constants later
    assert await meter.read("conductivity_stable") is True
    assert await meter.read("conductivity_ms_cm") == pytest.approx(12.88 / 1.03, rel=0.005)
    t = clock.t
    await meter.read_conductivity()
    assert clock.t == t  # settled long ago: nothing to wait for


async def test_conductivity_in_air_reads_zero_and_range_and_timeout() -> None:
    meter, clock = await _make(_CondMeter)
    meter.sim_cond_liquid_ms_cm = 0.0
    await meter.read_conductivity()
    assert await meter.conductivity_ms_cm() == pytest.approx(0.0, abs=0.003)
    assert await meter.conductivity_ms_cm() >= 0.0
    meter.sim_cond_liquid_ms_cm = 50.0
    t = clock.t
    with pytest.raises(CommandTimeoutError, match="did not settle"):
        await meter.read_conductivity(timeout_s=1.0)
    assert clock.t - t == pytest.approx(1.0)
    meter.sim_cond_liquid_ms_cm = 3000.0
    await meter.read_conductivity(stable_only=False)
    clock.advance(100)
    with pytest.raises(DeviceError, match="range"):
        await meter.read_conductivity()
    with pytest.raises(DeviceError, match="range"):
        await meter.read("conductivity_ms_cm")
    meter.sim_cond_liquid_ms_cm = 1.0
    meter.sim_cond_temperature_c = 130.0
    with pytest.raises(DeviceError, match="temperature sensor"):
        await meter.read("conductivity_ms_cm")


async def test_a_calibration_in_the_wrong_liquid_is_refused_or_wrong() -> None:
    meter, _ = await _make(_CondMeter)
    meter.sim_cond_standard_as_stated = False  # the probe stays where it is, whatever is stated
    meter.sim_cond_liquid_ms_cm = 0.0  # it hangs in air
    await meter.read_conductivity()
    with pytest.raises(DeviceError, match="implausible cell constant"):
        await meter.calibrate_conductivity(1.413)
    assert await meter.cell_constant_per_cm() == 1.0
    assert meter.sim_cond_calibrated_at is None
    meter.sim_cond_liquid_ms_cm = 1.0
    await meter.read_conductivity()
    calibration = await meter.calibrate_conductivity(1.413)  # "it is in 1413 uS/cm" - it is not
    assert calibration["cell_constant_per_cm"] == pytest.approx(1.03 * 1.413, rel=0.01)
    assert (await meter.read_conductivity())["conductivity_ms_cm"] == pytest.approx(1.413, rel=0.01)


async def test_stop_abandons_a_conductivity_calibration() -> None:
    meter, clock = await _make_stepped(_CondMeter)
    task = _start(meter.calibrate_conductivity(111.8))
    await clock.advance(10.0)
    await meter.stop()
    await meter.stop()
    await clock.advance(1.0)  # the command notices within a second
    with pytest.raises(CommandStoppedError, match="calibration was stopped after 1[01] s of measuring"):
        await task
    assert await meter.cell_constant_per_cm() == 1.0
    assert meter.sim_cond_calibrated_at is None


async def test_cancelling_a_conductivity_calibration_stores_nothing() -> None:
    meter, clock = await _make_stepped(_CondMeter)
    task = _start(meter.calibrate_conductivity(12.88))
    await clock.advance(10.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await meter.cell_constant_per_cm() == 1.0
    assert meter.sim_cond_calibrated_at is None
    assert (await clock.run(meter.read_conductivity()))["calibration_valid"] is False


async def test_conductivity_readings_are_seeded() -> None:
    a, _ = await _make(_CondMeter, seed=9)
    b, _ = await _make(_CondMeter, seed=9)
    first = [await a.conductivity_ms_cm() for _ in range(5)]
    assert first == [await b.conductivity_ms_cm() for _ in range(5)]
    assert len(set(first)) > 1  # noise is there
    assert await a.read_conductivity() == await b.read_conductivity()


# -- time: late timers and the devices' own clock ---------------------------------------


async def test_late_timers_do_not_add_up_over_the_phases_of_a_command() -> None:
    # At a large time_scale every timer of the machine fires late by many simulated seconds.
    # A command may then return one timer late, not one timer late per phase.
    late = 10.0
    mover, clock = await _make(_Mover, late=late)
    await mover.move_labware("hotel_1_shelf_1", "reader_tray")  # 9 s in six phases
    assert 9.0 <= clock.t <= 9.0 + late + 0.25
    assert mover.sim_transport_occupied == {"hotel_1_shelf_2", "reader_tray"}

    door, clock = await _make(_Door, late=late)
    await door.open_door()  # 3 s
    assert 3.0 <= clock.t <= 3.0 + late + 0.25
    assert await door.door_state() == "open"

    peeler, clock = await _make(_Peeler, late=late)
    await peeler.peel_plate()  # 12.5 s in four phases
    assert 12.5 <= clock.t <= 12.5 + late + 1.0
    assert peeler.sim_peeler_seal_on is False

    sealer, clock = await _make(_Sealer, late=late)
    sealer.sim_sealer_head_c = 170.0
    sealer.sim_sealer_setpoint_c = 170.0
    await sealer.seal_plate(170.0, 2.0)  # 10 s in three phases
    assert 10.0 <= clock.t <= 10.0 + late + 1.0
    assert await sealer.seals_remaining_count() == 499


async def test_late_timers_change_no_reading_and_no_calibration() -> None:
    results = []
    for late in (0.0, 7.3, 45.0):
        ph_meter, _ = await _make(_PhMeter, late=late, seed=21)
        outcome: list[Any] = [await ph_meter.calibrate_ph(7.0)]
        outcome.append(await ph_meter.calibrate_ph(4.0, point_index=2))
        ph_meter.sim_ph_liquid = 9.2
        # 41.7 s to settle: with a timeout of 45 s that is a reading, however late the timer.
        outcome.append(await ph_meter.read_ph(timeout_s=45.0))
        ph_meter.sim_ph_liquid = 2.0
        with pytest.raises(CommandTimeoutError):  # 43.6 s to settle: with 40 s that is a timeout
            await ph_meter.read_ph(timeout_s=40.0)
        cond_meter, _ = await _make(_CondMeter, late=late, seed=21)
        outcome.append(await cond_meter.calibrate_conductivity(12.88))
        cond_meter.sim_cond_liquid_ms_cm = 1.413
        outcome.append(await cond_meter.read_conductivity())
        results.append(outcome)
    assert results[0] == results[1] == results[2]


async def test_late_timers_do_not_change_how_many_numbers_a_scan_draws() -> None:
    # The device's seeded generator is shared by everything it reads: a scan that drew a number
    # more or less would change every reading after it.
    following = []
    for late in (0.0, 0.4, 5.0):
        scanner, clock = await _make(_Scanner, late=late, seed=13)
        scanner.sim_barcode_in_view = None
        with pytest.raises(CommandTimeoutError):
            await scanner.read_barcode(timeout_s=3.0)
        assert 3.0 <= clock.t <= 3.0 + 2 * late + 1e-9
        following.append(scanner.rng.random())
    assert following[0] == following[1] == following[2]


async def test_same_seed_same_calls_same_results_on_the_devices_own_clock() -> None:
    # On the devices' own clock the timers of the machine decide when a command wakes up.  What
    # the commands return must not depend on it: the same at any time_scale, and every time.
    async def session(time_scale: float) -> list[Any]:
        cell = _Workcell("dev", options={"time_scale": time_scale, "seed": 42})
        await cell.connect()
        out: list[Any] = [await cell.read_barcode()]
        cell.sim_barcode_in_view = None
        with pytest.raises(CommandTimeoutError):
            await cell.read_barcode(timeout_s=1.0)
        out.append([await cell.ph() for _ in range(3)])
        out.append(await cell.calibrate_ph(7.0))
        out.append(await cell.calibrate_ph(4.0, point_index=2))
        cell.sim_ph_liquid = 9.2
        out.append(await cell.read_ph())
        out.append(await cell.calibrate_conductivity(1.413))
        cell.sim_cond_liquid_ms_cm = 12.88
        out.append(await cell.read_conductivity())
        await cell.disconnect()
        return out

    reference = await session(2000.0)
    assert await session(20_000.0) == reference
    assert await session(20_000.0) == reference


async def test_on_its_own_clock_a_move_is_never_early() -> None:
    mover = _Mover("dev", options={"time_scale": 500, "seed": 1})
    await mover.connect()
    start = mover.clock.now()
    await mover.move_labware("hotel_1_shelf_1", "reader_tray")
    took = mover.clock.now() - start
    assert took >= 9.0 - 1e-6
    assert took < 9.0 + 500 * 5.0  # late by timers of the machine only: less than 5 s of real time
    assert mover.sim_transport_occupied == {"hotel_1_shelf_2", "reader_tray"}
    await mover.disconnect()
