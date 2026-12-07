"""Tests of the simulated absorbance, fluorescence and luminescence readers, the cuvette
spectrophotometer and the imager.

Nearly every test replaces the device's clock by one that the test controls,
so that nothing here races against real time:

* :class:`_ManualClock` moves when something sleeps on it (or the test
  advances it): a read can be checked to take exactly the time it should, and
  two devices with the same seed give identical readings;
* :class:`_LateClock` is a manual clock whose timers all fire late, as they do
  in real time - very late in simulated time when ``time_scale`` is large;
* :class:`_SteppedClock` moves only as far as the test lets it, which is how a
  command is caught halfway: to cancel it, to stop it, to start another one.

Only the conformance kit (which cancels after a real 10 ms) and the test that
a read gives the event loop its turn run on the device's own scaled clock;
neither asserts anything about how long real time took.
"""

from __future__ import annotations

import asyncio
import heapq
import math
import statistics
from collections.abc import Coroutine
from typing import Any, TypeVar

import pytest
from pydantic import ConfigDict

from labmux import Lab
from labmux.capabilities.absorbance_reading import AbsorbanceReading, AbsorbanceResult
from labmux.capabilities.cuvette_spectrophotometry import CuvetteSpectrophotometry, Spectrum
from labmux.capabilities.fluorescence_reading import FluorescenceReading, FluorescenceResult
from labmux.capabilities.imaging import ImageResult, Imaging
from labmux.capabilities.luminescence_reading import LuminescenceReading
from labmux.capability import capability_spec, class_interface
from labmux.device import Device
from labmux.errors import CommandStoppedError, InterlockError, InvalidParametersError
from labmux.jobs import JobState
from labmux.registry import Registry
from labmux.registry import registry as default_registry
from labmux.sim.absorbance_reading import SimAbsorbanceReading
from labmux.sim.base import SimClock, SimDevice, SimOptions
from labmux.sim.cuvette_spectrophotometry import SimCuvetteSpectrophotometry
from labmux.sim.fluorescence_reading import SimFluorescenceReading
from labmux.sim.imaging import SimImaging
from labmux.sim.luminescence_reading import SimLuminescenceReading
from labmux.sim.twin import build_twin
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio


# -- clocks -----------------------------------------------------------------------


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
    """A manual clock on which every timer fires ``late_s`` simulated seconds late.

    A sleep of zero is no timer, only a turn of the event loop, and costs nothing.
    """

    def __init__(self, late_s: float) -> None:
        super().__init__()
        self.late_s = late_s

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.t += seconds + self.late_s
        await asyncio.sleep(0)


async def _settle() -> None:
    """Let every task run until it waits for the clock again."""
    for _ in range(10):
        await asyncio.sleep(0)


class _SteppedClock(SimClock):
    """Simulated time that moves only when the test runs it.

    Whoever sleeps on it waits until the test lets that much time pass with :meth:`run`.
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

    async def somebody_sleeps(self) -> None:
        """Wait - in turns of the event loop, not in time - until a command waits on this clock."""
        for _ in range(10_000):
            if any(not woken.done() for _, _, woken in self._sleepers):
                return
            await asyncio.sleep(0)
        raise AssertionError("nothing came to wait on the clock")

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


# -- devices ----------------------------------------------------------------------


class _Options(SimOptions):
    """SimOptions that also accept the mixins' tunables."""

    model_config = ConfigDict(extra="allow")


class _AbsReader(SimAbsorbanceReading, SimDevice):
    """Test absorbance reader."""

    driver = "test.absorbance_reader"
    Options = _Options


class _FlReader(SimFluorescenceReading, SimDevice):
    """Test fluorescence reader."""

    driver = "test.fluorescence_reader"
    Options = _Options


class _LumReader(SimLuminescenceReading, SimDevice):
    """Test luminescence reader."""

    driver = "test.luminescence_reader"
    Options = _Options


class _Spectro(SimCuvetteSpectrophotometry, SimDevice):
    """Test spectrophotometer."""

    driver = "test.spectrophotometer"
    Options = _Options


class _Imager(SimImaging, SimDevice):
    """Test imager."""

    driver = "test.imager"
    Options = _Options


class _Multimode(SimAbsorbanceReading, SimFluorescenceReading, SimLuminescenceReading, SimImaging, SimDevice):
    """Test multimode imaging reader."""

    driver = "test.multimode_reader"
    Options = _Options


_SIMULATORS: dict[str, type] = {
    "absorbance_reading": SimAbsorbanceReading,
    "fluorescence_reading": SimFluorescenceReading,
    "luminescence_reading": SimLuminescenceReading,
    "cuvette_spectrophotometry": SimCuvetteSpectrophotometry,
    "imaging": SimImaging,
}


class _Everything(
    SimAbsorbanceReading,
    SimFluorescenceReading,
    SimLuminescenceReading,
    SimCuvetteSpectrophotometry,
    SimImaging,
    SimDevice,
):
    """Every simulator of this group on one device."""

    driver = "test.everything_optical"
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
    """A connected device on a manual clock, and the clock."""
    clock = _ManualClock()
    return await _on(cls, clock, **options), clock


async def _start(command: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
    """Start a command and let it run until it waits for the clock."""
    task = asyncio.ensure_future(command)
    await _settle()
    assert not task.done(), "the command ended before it waited for the clock"
    return task


def _outcome(task: asyncio.Task[_T]) -> _T:
    """What a command returned (or raise what it raised); it must have ended."""
    assert task.done(), "the command is still waiting for the clock"
    return task.result()


async def _cancel(task: asyncio.Task[Any]) -> None:
    """Cancel a command that is under way and see it end as cancelled."""
    assert not task.done(), "the command ended before the test could cancel it"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _state(device: object, name: str) -> Any:
    """A simulation attribute as it is now.

    Read through a function, so that the type checker does not pin the value between asserts.
    """
    return getattr(device, name)


# -- conformance and completeness ------------------------------------------------

_ROW_A = [f"A{column}" for column in range(1, 13)]

# The kit runs each command once, then starts it again and cancels it after 10 ms of real time.
# With these options and parameters a command takes some tens of milliseconds, so the cancellation
# normally lands halfway (if the machine is slow and it lands after the end, the kit skips it).
_KIT = {"seed": 3, "time_scale": 200}
_CASES: list[tuple[type[Device], type, dict[str, Any], dict[str, dict[str, Any]]]] = [
    (_AbsReader, AbsorbanceReading, {}, {"read_absorbance": {"wavelengths_nm": [450, 600], "wells": _ROW_A}}),
    (
        _FlReader,
        FluorescenceReading,
        {},
        {"read_fluorescence": {"excitation_nm": 485, "emission_nm": 525, "wells": _ROW_A}},
    ),
    (
        _LumReader,
        LuminescenceReading,
        {},
        {"read_luminescence": {"integration_time_s": 0.5, "wells": _ROW_A}},
    ),
    (
        _Spectro,
        CuvetteSpectrophotometry,
        {"cuvette_scan_nm_s": 100.0},
        {
            "measure_blank": {},
            "measure_absorbance": {"wavelengths_nm": [260, 280], "cell_index": 2},
            "measure_spectrum": {"start_nm": 200, "end_nm": 800, "step_nm": 2},
        },
    ),
    (
        _Imager,
        Imaging,
        {},
        {"capture_image": {"well": "H12", "optical_channel": "gfp", "autofocus": True, "exposure_s": 2}},
    ),
]
_IDS = [case[1].__name__ for case in _CASES]


@pytest.mark.parametrize(("cls", "capability", "options", "exercise"), _CASES, ids=_IDS)
async def test_conformance(
    cls: type[Device], capability: type, options: dict[str, Any], exercise: dict[str, dict[str, Any]]
) -> None:
    report = await check_driver(cls, exercise=exercise, options={**_KIT, **options})
    assert report.ok, report.summary()
    assert report.warnings == [], report.summary()
    assert set(exercise) <= set(report.exercised)
    assert report.not_exercised == [], report.summary()
    assert report.not_cancelled == [], report.summary()


@pytest.mark.parametrize(("cls", "capability", "options", "exercise"), _CASES, ids=_IDS)
def test_every_member_is_implemented(
    cls: type[Device], capability: type, options: object, exercise: object
) -> None:
    spec = capability_spec(capability)
    interface = class_interface(cls)
    assert set(spec.commands) <= set(interface.commands)
    assert set(spec.properties) <= set(interface.properties)
    assert issubclass(_SIMULATORS[spec.id], capability)


def test_the_simulators_are_registered_for_generic_twins() -> None:
    for capability_id, mixin in _SIMULATORS.items():
        assert default_registry.get("simulators", capability_id) is mixin


def test_mixins_leave_the_device_hooks_alone() -> None:
    # A mixin that defined one of these would replace SimDevice's, and with it every other mixin's part.
    for mixin in _SIMULATORS.values():
        for name in ("setup", "stop", "precheck", "__init__", "Options", "on_connect"):
            assert name not in vars(mixin), f"{mixin.__name__} defines {name}"


_EVERYTHING: dict[str, dict[str, Any]] = {
    "read_absorbance": {"wavelengths_nm": [450, 600], "wells": _ROW_A},
    "read_fluorescence": {"excitation_nm": 485, "emission_nm": 525, "wells": _ROW_A},
    "read_luminescence": {"integration_time_s": 0.5, "wells": _ROW_A},
    "measure_blank": {},
    "measure_absorbance": {"wavelengths_nm": [260, 280], "cell_index": 2},
    "measure_spectrum": {"start_nm": 200, "end_nm": 800, "step_nm": 2},
    "capture_image": {"well": "B3", "optical_channel": "gfp", "autofocus": True},
}


async def test_all_mixins_compose_on_one_device_and_conform() -> None:
    report = await check_driver(_Everything, exercise=_EVERYTHING, options={"seed": 3, "time_scale": 20_000})
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()
    interface = class_interface(_Everything)
    for capability in (c for c in _Everything.__mro__ if c.__module__.startswith("labmux.capabilities.")):
        spec = capability_spec(capability)
        assert set(spec.commands) <= set(interface.commands)
        assert set(spec.properties) <= set(interface.properties)


async def test_on_one_device_every_model_keeps_its_own_state_and_reading_properties_changes_nothing() -> None:
    async def session(read_properties: bool) -> tuple[list[Any], float]:
        device, clock = await _make(_Everything, seed=5)
        results = []
        for command, params in _EVERYTHING.items():
            if read_properties:
                for name in sorted(device.properties):
                    assert await device.read(name) == await device.read(name)
            results.append(await device.invoke(command, params))
        return results, clock.now()

    plain = await session(read_properties=False)
    assert plain == await session(read_properties=True)
    # Each command took its own time, one after the other, on the shared clock.
    assert plain[1] == pytest.approx(
        2 * (0.5 + 12 * 0.35)  # absorbance at two wavelengths
        + 1.0
        + 12 * 0.35  # fluorescence with its gain pre-read
        + 12 * (0.1 + 0.5)  # luminescence
        + 91.0  # blank
        + 1.0
        + 2 * 0.5  # cell change, two wavelengths
        + 1.0
        + 60.0  # cell change back, scan
        # image: stage, filter, focus travel, autofocus, metering, exposure, storing
        + (9.0 * math.hypot(1, 2) / 25.0 + 0.2)
        + 0.3
        + 7.0 / 2.0
        + 1.5
        + 0.2
        + 0.1
        + 0.1,
        abs=0.05,
    )


async def test_a_multimode_reader_composes_and_shares_one_plate() -> None:
    exercise: dict[str, dict[str, Any]] = {
        "read_absorbance": {"wavelengths_nm": [450], "wells": _ROW_A},
        "read_fluorescence": {"excitation_nm": 485, "emission_nm": 525, "wells": _ROW_A},
        "read_luminescence": {"integration_time_s": 0.5, "wells": _ROW_A},
        "capture_image": {"well": "A1"},
    }
    report = await check_driver(_Multimode, exercise=exercise, options={"seed": 3, "time_scale": 20_000})
    assert report.ok, report.summary()
    reader, _ = await _make(_Multimode)
    reader.sim_reader_plate_present = False
    for command, params in exercise.items():
        with pytest.raises(InterlockError, match="no plate"):
            await reader.precheck(command, params)
    await reader.precheck("capture_image", {})  # imaging where the stage is needs no plate
    # One plate, one format: what the reader is set up for is what the imager finds wells on.
    reader.sim_reader_plate_present = True
    reader.sim_reader_plate_format = 384
    assert len((await reader.invoke("read_luminescence", {}))["luminescence_rlu"]) == 384
    await reader.precheck("capture_image", {"well": "P24"})
    await reader.precheck("read_absorbance", {"wavelengths_nm": [450], "wells": ["P24"]})


# -- generic twins ------------------------------------------------------------------


class _FakeReader(Device, AbsorbanceReading, FluorescenceReading):
    """A real driver as a twin sees it: a filter reader for 384- and 1536-well plates, top optics only."""

    driver = "fake.reader"
    limits = {
        "read_absorbance": {
            "wavelengths_nm": {"min": 340, "max": 1000},
            "plate_format": {"allowed": [384, 1536]},
        },
        "read_fluorescence": {"gain": {"min": 0, "max": 4095}, "plate_format": {"allowed": [384, 1536]}},
    }
    unsupported_params = {
        "read_absorbance": ["settle_time_s"],
        "read_fluorescence": ["optics", "focal_height_mm"],
    }

    async def stop(self) -> None:
        return None

    async def read_absorbance(
        self,
        wavelengths_nm: list[float],
        plate_format: int | None = None,
        wells: list[str] | None = None,
        flash_count: int | None = None,
        settle_time_s: float | None = None,
    ) -> AbsorbanceResult:
        return AbsorbanceResult(readings=[])

    async def read_fluorescence(
        self,
        excitation_nm: float,
        emission_nm: float,
        plate_format: int | None = None,
        wells: list[str] | None = None,
        gain: float | None = None,
        optics: str | None = None,
        focal_height_mm: float | None = None,
        flash_count: int | None = None,
    ) -> FluorescenceResult:
        return FluorescenceResult(excitation_nm=excitation_nm, emission_nm=emission_nm, fluorescence_rfu={})


class _FakeScope(Device, Imaging, CuvetteSpectrophotometry):
    """A real driver as a twin sees it: its own channel names, a short focus drive, a 12-cell NIR photometer."""

    driver = "fake.scope"
    limits = {
        "capture_image": {
            "optical_channel": {"allowed": ["bf", "cy5"]},
            "objective": {"allowed": ["2x", "60x"]},
            "focus_z_mm": {"min": 0, "max": 5},
        },
        "measure_blank": {"cell_index": {"max": 12}},
        "measure_absorbance": {"wavelengths_nm": {"min": 200, "max": 3300}, "cell_index": {"max": 12}},
        "measure_spectrum": {
            "start_nm": {"min": 200, "max": 3300},
            "end_nm": {"min": 200, "max": 3300},
            "cell_index": {"max": 12},
        },
    }

    async def stop(self) -> None:
        return None

    async def capture_image(
        self,
        exposure_s: float | None = None,
        gain: float | None = None,
        optical_channel: str | None = None,
        objective: str | None = None,
        well: str | None = None,
        focus_z_mm: float | None = None,
        autofocus: bool = False,
    ) -> ImageResult:
        return ImageResult(artifact_uri="file:///nowhere.tif", width_px=1, height_px=1)

    async def measure_blank(self, cell_index: int = 1) -> None:
        return None

    async def measure_absorbance(self, wavelengths_nm: list[float], cell_index: int = 1) -> Spectrum:
        return Spectrum(wavelengths_nm=[], absorbance_au=[])

    async def measure_spectrum(
        self, start_nm: float, end_nm: float, step_nm: float = 1.0, cell_index: int = 1
    ) -> Spectrum:
        return Spectrum(wavelengths_nm=[], absorbance_au=[])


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


async def test_generic_twin_of_a_plate_reader_conforms_and_accepts_what_the_driver_accepts() -> None:
    twin_cls, missing = build_twin(_FakeReader, registry=_registry())
    assert missing == []
    exercise: dict[str, dict[str, Any]] = {
        "read_absorbance": {"wavelengths_nm": [450, 600], "wells": ["A1", "P24"]},
        "read_fluorescence": {"excitation_nm": 485, "emission_nm": 525, "wells": ["A1", "P24"]},
    }
    report = await check_driver(twin_cls, exercise=exercise, options={"seed": 3, "time_scale": 20_000})
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()

    twin = await _on(twin_cls, _ManualClock())
    assert sorted(twin.commands) == ["read_absorbance", "read_fluorescence"]
    # The reader is set up for a plate that the driver takes, not for the simulator's own default.
    assert _state(twin, "sim_reader_plate_format") == 384
    whole = await twin.invoke("read_absorbance", {"wavelengths_nm": [450]})
    assert len(whole["readings"][0]["absorbance_au"]) == 384
    # Everything within the driver's limits: a twin without options must not object.
    for gain in (300, 2000, 4095):
        params = twin.resolve(
            "read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "gain": gain, "wells": ["A1"]}
        )
        await twin.precheck("read_fluorescence", params)
        assert (await twin.run_resolved("read_fluorescence", params))["gain"] == gain
    # The gain that the reader chooses by itself stays within them too, however dim the plate.
    dark = await twin.invoke("read_fluorescence", {"excitation_nm": 600, "emission_nm": 700, "wells": ["A1"]})
    assert dark["gain"] == 4095
    with pytest.raises(InvalidParametersError):  # the driver's own limits still hold
        twin.resolve("read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "gain": 5000})
    with pytest.raises(InvalidParametersError):
        twin.resolve("read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "optics": "bottom"})
    with pytest.raises(InvalidParametersError):
        twin.resolve("read_absorbance", {"wavelengths_nm": [450], "plate_format": 96})


async def test_generic_twin_of_an_imaging_photometer_conforms_and_accepts_what_the_driver_accepts() -> None:
    twin_cls, missing = build_twin(_FakeScope, registry=_registry())
    assert missing == []
    exercise: dict[str, dict[str, Any]] = {
        "measure_blank": {"cell_index": 12},
        "measure_absorbance": {"wavelengths_nm": [260, 2500]},
        "measure_spectrum": {"start_nm": 1000, "end_nm": 3000, "step_nm": 10},
        "capture_image": {"well": "B3", "optical_channel": "cy5", "objective": "60x", "autofocus": True},
    }
    report = await check_driver(twin_cls, exercise=exercise, options={"seed": 3, "time_scale": 20_000})
    assert report.ok, report.summary()
    assert report.not_exercised == [], report.summary()

    for seed in range(6):  # whichever way the plate happens to be tilted
        twin = await _on(twin_cls, _ManualClock(), seed=seed)
        assert sorted(twin.commands) == sorted(class_interface(_FakeScope).commands)
        assert dict(twin.properties) == {}  # the driver offers none of the optional members
        # The channel and objective in place are the driver's, not the simulator's built-in ones.
        assert (_state(twin, "sim_imaging_channel"), _state(twin, "sim_imaging_objective")) == ("bf", "2x")
        for focus in (0, 2.5, 5):  # the whole of the driver's focus range is clear of the plate
            await twin.precheck("capture_image", twin.resolve("capture_image", {"focus_z_mm": focus}))
        await twin.invoke("capture_image", exercise["capture_image"])
        record = _state(twin, "sim_imaging_images")[-1]
        assert (record["channel"], record["objective"], record["in_focus"]) == ("cy5", "60x", True)
        assert 0 <= record["focus_z_mm"] <= 5
        for command, params in exercise.items():
            if command != "capture_image":
                await twin.precheck(command, twin.resolve(command, params))
    with pytest.raises(InvalidParametersError):  # the driver's own limits still hold
        twin.resolve("capture_image", {"optical_channel": "gfp"})
    with pytest.raises(InvalidParametersError):
        twin.resolve("capture_image", {"focus_z_mm": 5.01})
    with pytest.raises(InvalidParametersError):
        twin.resolve("measure_blank", {"cell_index": 13})


# -- time, for every simulator ----------------------------------------------------

_TIMED: list[tuple[type[Device], dict[str, Any], str, dict[str, Any], float]] = [
    (_AbsReader, {}, "read_absorbance", {"wavelengths_nm": [450]}, 0.5 + 96 * 0.35),
    (_FlReader, {}, "read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "gain": 100}, 96 * 0.35),
    (
        _LumReader,
        {"luminescence_half_life_s": 60.0},
        "read_luminescence",
        {"integration_time_s": 2.0, "wells": [f"{row}1" for row in "ABCDEFGH"]},
        8 * 2.1,
    ),
    (_Spectro, {}, "measure_blank", {"cell_index": 2}, 1.0 + 91.0),
    (_Spectro, {}, "measure_spectrum", {"start_nm": 200, "end_nm": 800, "step_nm": 5, "cell_index": 3}, 61.0),
    (_Spectro, {}, "measure_absorbance", {"wavelengths_nm": [260, 280, 320], "cell_index": 1}, 1.5),
    (
        _Imager,
        {},
        "capture_image",
        {"well": "H12", "objective": "20x", "optical_channel": "gfp", "autofocus": True, "exposure_s": 30},
        (9.0 * math.hypot(7, 11) / 25.0 + 0.2) + 2.0 + 0.3 + 3.0 / 2.0 + 1.5 + 30.0 + 0.1,
    ),
]
_TIMED_IDS = [case[2] for case in _TIMED]


@pytest.mark.parametrize(("cls", "options", "command", "params", "nominal_s"), _TIMED, ids=_TIMED_IDS)
async def test_late_timers_change_neither_the_readings_nor_much_of_the_duration(
    cls: type[Device], options: dict[str, Any], command: str, params: dict[str, Any], nominal_s: float
) -> None:
    # With time_scale 100000 a timer that fires 0.3 ms late is 30 simulated seconds late.  A command
    # that counts its sleeps instead of looking at the clock adds those up - a plate read of half a
    # minute becomes one of 50 minutes - and a model that takes "now" when the command wakes up
    # gives different readings the faster the simulation runs.
    late = 30.0
    exact, exact_clock = await _make(cls, **options)
    expected = await exact.invoke(command, params)
    assert exact_clock.now() == pytest.approx(nominal_s, abs=0.05)

    device = await _on(cls, clock := _LateClock(late), **options)
    assert await device.invoke(command, params) == expected
    assert nominal_s - 0.05 <= clock.now() <= nominal_s + late + 1.0
    if isinstance(device, SimImaging):
        assert device.sim_imaging_images == _state(exact, "sim_imaging_images")  # taken_at included
        assert device.sim_imaging_focus_z_mm == _state(exact, "sim_imaging_focus_z_mm")


_LONG_STEPS: list[tuple[type[Device], dict[str, Any], str, dict[str, Any]]] = [
    (_AbsReader, {}, "read_absorbance", {"wavelengths_nm": [450], "wells": ["A1"], "settle_time_s": 60}),
    (
        _FlReader,
        {"fluorescence_flash_s": 0.1},
        "read_fluorescence",
        {"excitation_nm": 485, "emission_nm": 525, "gain": 100, "wells": ["A1"], "flash_count": 1000},
    ),
    (_LumReader, {}, "read_luminescence", {"integration_time_s": 600, "wells": ["A1"]}),
    (_Spectro, {"cuvette_scan_nm_s": 1.0}, "measure_blank", {}),
    (_Spectro, {"cuvette_point_s": 100.0}, "measure_absorbance", {"wavelengths_nm": [260]}),
    (_Imager, {}, "capture_image", {"exposure_s": 3600}),
    (_Imager, {"imaging_stage_mm_s": 0.5}, "capture_image", {"well": "H12"}),
]
_LONG_IDS = [f"{case[2]}{index}" for index, case in enumerate(_LONG_STEPS)]


@pytest.mark.parametrize(("cls", "options", "command", "params"), _LONG_STEPS, ids=_LONG_IDS)
async def test_a_stop_ends_a_command_within_a_simulated_second_however_long_its_step(
    cls: type[Device], options: dict[str, Any], command: str, params: dict[str, Any]
) -> None:
    clock = _SteppedClock()
    device = await _on(cls, clock, **options)
    task = await _start(device.invoke(command, params))
    await clock.run(20.3)
    assert not task.done()
    await device.stop()
    await device.stop()  # idempotent
    await clock.run(1.0)
    with pytest.raises(CommandStoppedError, match="was stopped") as refusal:
        _outcome(task)
    assert refusal.value.code == "stopped"
    assert refusal.value.hint
    # What a stop leaves behind: nothing stored, nothing kept, the plate inside, the lamp on.
    left_behind: dict[str, Any] = {
        "sim_reader_plate_present": True,
        "sim_absorbance_reads": 0,
        "sim_fluorescence_last_gain": None,
        "sim_cuvette_blank_sample_au": None,
        "sim_imaging_images": [],
        "sim_imaging_shutter_open": False,
        "sim_imaging_illumination_on": False,
        "sim_imaging_stage_moving": False,
    }
    for name, value in left_behind.items():
        if hasattr(device, name):
            assert _state(device, name) == value, name
    if "lamp_ready" in device.properties:
        assert await device.read("lamp_ready") is True
    # The device is ready for the next command at once.
    again = await _start(device.invoke(command, params))
    await _cancel(again)


@pytest.mark.parametrize(
    ("cls", "command", "params"),
    [
        (_AbsReader, "read_absorbance", {"wavelengths_nm": [450, 600], "plate_format": 1536}),
        (
            _FlReader,
            "read_fluorescence",
            {"excitation_nm": 485, "emission_nm": 525, "gain": 100, "plate_format": 1536},
        ),
        (_LumReader, "read_luminescence", {"integration_time_s": 0.001, "plate_format": 1536}),
    ],
    ids=["read_absorbance", "read_fluorescence", "read_luminescence"],
)
async def test_a_read_gives_the_event_loop_its_turn_at_any_time_scale(
    cls: type[Device], command: str, params: dict[str, Any]
) -> None:
    # At the largest time_scale a well takes about a microsecond of real time, so the read is behind
    # its timeline from the first well on and never has anything to wait for.  It must still let the
    # event loop run between wells, or it can be neither cancelled nor stopped and holds up the lab.
    reader = cls("dev", options={"seed": 7, "time_scale": 100_000})
    await reader.connect()
    task = asyncio.ensure_future(reader.invoke(command, params))
    turns = 0
    while not task.done() and turns < 50:
        await asyncio.sleep(0)
        turns += 1
    assert not task.done(), f"1536 wells were read within {turns} turns of the event loop"
    await _cancel(task)


async def test_through_a_lab_interlocks_refuse_the_request_and_cancelling_stops_the_device() -> None:
    reader = _Everything("reader", options={"seed": 1})
    reader.clock = clock = _SteppedClock()
    lab = Lab("optical", description="A lab for tests.")
    lab.add_device(reader)
    async with lab:
        reader.sim_reader_plate_present = False
        with pytest.raises(InterlockError, match="no plate"):  # when asked, not when it would have run
            await lab.submit("reader", "read_absorbance", {"wavelengths_nm": [450]})
        with pytest.raises(InvalidParametersError, match="too close"):
            await lab.submit("reader", "read_fluorescence", {"excitation_nm": 485, "emission_nm": 490})
        with pytest.raises(InvalidParametersError, match="into the plate"):
            await lab.submit("reader", "capture_image", {"focus_z_mm": 50})
        reader.sim_reader_plate_present = True

        job = await lab.submit("reader", "capture_image", {"exposure_s": 600})
        await clock.somebody_sleeps()  # however many steps the lab takes before the command runs
        await clock.run(30.0)
        assert _state(job, "state") is JobState.RUNNING
        assert job.progress == pytest.approx(0.7) and "exposing" in job.message
        assert reader.sim_imaging_shutter_open and reader.sim_imaging_illumination_on
        await lab.cancel(job.id)
        await clock.run(1.0)
        assert await job.wait(5)
        assert _state(job, "state") is JobState.CANCELLED
        assert job.device_stop == {"device_id": "reader", "outcome": "stopped"}
        assert not _state(reader, "sim_imaging_shutter_open")
        assert not _state(reader, "sim_imaging_illumination_on")
        assert reader.sim_imaging_images == []

        job = await lab.submit("reader", "measure_absorbance", {"wavelengths_nm": [260, 280]})
        await clock.somebody_sleeps()
        await clock.run(2.0)
        assert await job.wait(5)
        assert _state(job, "state") is JobState.SUCCEEDED, job.error
        assert job.progress == 1.0
        assert job.result["wavelengths_nm"] == [260.0, 280.0] and job.result["blank_valid"] is False


# -- absorbance -------------------------------------------------------------------


async def test_absorbance_read_takes_its_time_and_returns_every_well_at_every_wavelength() -> None:
    reader, clock = await _make(_AbsReader)
    wells = ["A1", "A2", "A12", "H1"]
    result = await reader.invoke("read_absorbance", {"wavelengths_nm": [600, 450], "wells": wells})
    # Two monochromator moves of 0.5 s, then each well: 0.1 s move + 25 flashes of 10 ms.
    assert clock.now() == pytest.approx(2 * 0.5 + 8 * (0.1 + 0.25))
    assert [r["wavelength_nm"] for r in result["readings"]] == [600.0, 450.0]
    assert all(list(r["absorbance_au"]) == wells for r in result["readings"])
    assert "artifact_uri" not in result


async def test_absorbance_read_of_the_whole_plate_and_its_duration_depends_on_flashes() -> None:
    reader, clock = await _make(_AbsReader)
    result = await reader.invoke("read_absorbance", {"wavelengths_nm": [450]})
    assert len(result["readings"][0]["absorbance_au"]) == 96
    first = clock.now()
    assert first == pytest.approx(0.5 + 96 * 0.35)
    await reader.invoke("read_absorbance", {"wavelengths_nm": [450], "wells": ["A1"], "flash_count": 100})
    assert clock.now() - first == pytest.approx(0.5 + 0.1 + 1.0)
    await reader.invoke("read_absorbance", {"wavelengths_nm": [450], "wells": ["A1"], "settle_time_s": 2})
    assert clock.now() - first == pytest.approx(2 * (0.5 + 0.1) + 1.0 + 2.0 + 0.25)


async def test_absorbance_values_are_raw_and_structured() -> None:
    reader, _ = await _make(_AbsReader)
    reader.sim_absorbance_od[0][:3] = [2.0, 1.0, 0.5]
    result = await reader.invoke(
        "read_absorbance", {"wavelengths_nm": [450, 260, 977, 700], "wells": ["A1", "A2", "A3"]}
    )
    at_450, at_260, at_977, at_700 = (r["absorbance_au"] for r in result["readings"])
    # A two-fold dilution series on top of the plate's own absorbance: nothing is subtracted.
    assert at_450["A1"] == pytest.approx(2.0 + 0.045, abs=0.05)
    assert at_450["A1"] > at_450["A2"] > at_450["A3"]
    assert at_700["A3"] == pytest.approx(0.045, abs=0.01)
    # Polystyrene is nearly opaque deep in the UV; water absorbs near 977 nm, in proportion to its depth.
    assert all(v is not None and v > 0.7 for v in at_260.values())
    assert at_977["A3"] == pytest.approx(0.045 + 0.018 * 5.6, abs=0.01)
    deeper, _ = await _make(_AbsReader, reader_liquid_depth_mm=11.2)
    again = await deeper.invoke("read_absorbance", {"wavelengths_nm": [977], "wells": ["A3"]})
    assert again["readings"][0]["absorbance_au"]["A3"] == pytest.approx(0.045 + 0.018 * 11.2, abs=0.01)
    # The constant that path-length corrections rest on: 1 cm of water absorbs 0.18 at 977 nm, so the
    # 0.2 mL of a 96-well plate (5.6 mm deep) adds 0.10 there and nothing at 900 nm.
    reader.sim_absorbance_od[0][0] = 0.0
    assert reader.sim_absorbance_true_od("A1", 977.0) - reader.sim_absorbance_true_od("A1", 900.0) == (
        pytest.approx(0.18 * 0.56, abs=0.002)
    )


async def test_absorbance_over_range_is_null_not_clipped() -> None:
    reader, _ = await _make(_AbsReader)
    reader.sim_absorbance_od[1][0] = 6.0
    result = await reader.invoke("read_absorbance", {"wavelengths_nm": [450, 700], "wells": ["B1"]})
    assert result["readings"][0]["absorbance_au"]["B1"] is None
    assert result["readings"][1]["absorbance_au"]["B1"] is not None


async def test_absorbance_refusals() -> None:
    reader, clock = await _make(_AbsReader)
    for params in ({"wavelengths_nm": [450], "wells": ["H13"]}, {"wavelengths_nm": [450], "wells": ["I1"]}):
        with pytest.raises(InvalidParametersError):
            await reader.precheck("read_absorbance", params)
        with pytest.raises(InvalidParametersError):
            await reader.invoke("read_absorbance", params)
    # A 384-well plate has the wells that a 96-well plate lacks.
    await reader.precheck("read_absorbance", {"wavelengths_nm": [450], "plate_format": 384, "wells": ["P24"]})
    result = await reader.invoke(
        "read_absorbance", {"wavelengths_nm": [450], "plate_format": 384, "wells": ["P24"]}
    )
    assert list(result["readings"][0]["absorbance_au"]) == ["P24"]
    reader.sim_reader_plate_present = False
    before = clock.now()
    with pytest.raises(InterlockError, match="no plate"):
        await reader.precheck("read_absorbance", {"wavelengths_nm": [450]})
    with pytest.raises(InterlockError, match="no plate"):
        await reader.invoke("read_absorbance", {"wavelengths_nm": [450]})
    assert clock.now() == before  # refused before anything moved


async def test_absorbance_cancelled_read_returns_nothing_and_leaves_the_plate_inside() -> None:
    clock = _SteppedClock()
    reader = await _on(_AbsReader, clock)
    task = await _start(reader.invoke("read_absorbance", {"wavelengths_nm": [450]}))
    await clock.run(10.0)  # a third of the plate
    await _cancel(task)
    assert reader.sim_absorbance_reads == 0
    assert reader.sim_reader_plate_present
    done = await _start(reader.invoke("read_absorbance", {"wavelengths_nm": [450], "wells": ["A1"]}))
    await clock.run(0.5 + 0.35)
    assert list(_outcome(done)["readings"][0]["absorbance_au"]) == ["A1"]
    assert _state(reader, "sim_absorbance_reads") == 1


async def test_absorbance_a_second_read_takes_the_reader_over_and_the_first_is_stopped() -> None:
    clock = _SteppedClock()
    reader = await _on(_AbsReader, clock)
    first = await _start(reader.invoke("read_absorbance", {"wavelengths_nm": [450]}))
    await clock.run(10.0)
    second = await _start(reader.invoke("read_absorbance", {"wavelengths_nm": [600], "wells": ["A1", "A2"]}))
    await clock.run(0.5 + 2 * 0.35)
    with pytest.raises(CommandStoppedError, match="stopped"):
        _outcome(first)
    assert list(_outcome(second)["readings"][0]["absorbance_au"]) == ["A1", "A2"]
    assert reader.sim_absorbance_reads == 1


async def test_absorbance_noise_falls_with_the_number_of_flashes() -> None:
    reader, _ = await _make(_AbsReader)
    reader.sim_absorbance_od[0][0] = 0.0  # an empty well: 0.045 from the plate

    async def spread(flashes: int) -> float:
        values: list[float] = []
        for _ in range(40):
            result = await reader.invoke(
                "read_absorbance", {"wavelengths_nm": [600], "wells": ["A1"], "flash_count": flashes}
            )
            values.append(result["readings"][0]["absorbance_au"]["A1"])
        assert statistics.mean(values) == pytest.approx(0.045, abs=0.01)
        return statistics.stdev(values)

    single, many = await spread(1), await spread(400)
    assert single == pytest.approx(0.002 * 5, rel=0.5)  # 0.002 OD at 25 flashes
    assert many < single / 5  # twenty times less in the model; five leaves room for chance


async def test_absorbance_is_deterministic_for_a_seed() -> None:
    params = {"wavelengths_nm": [450, 405], "wells": ["A1", "C5", "H12"]}
    one, _ = await _make(_AbsReader, seed=11)
    two, _ = await _make(_AbsReader, seed=11)
    other, _ = await _make(_AbsReader, seed=12)
    first = await one.invoke("read_absorbance", params)
    assert first == await two.invoke("read_absorbance", params)
    assert first != await other.invoke("read_absorbance", params)


# -- fluorescence ------------------------------------------------------------------


async def test_fluorescence_auto_gain_puts_the_brightest_well_near_80_percent() -> None:
    reader, clock = await _make(_FlReader)
    wells = ["A1", "B1", "C1", "D1"]
    result = await reader.invoke(
        "read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "wells": wells}
    )
    values = result["fluorescence_rfu"]
    assert list(values) == wells
    brightest = max(v for v in values.values() if v is not None)
    assert brightest == pytest.approx(0.8 * 65535, rel=0.03)
    assert result["gain"] is not None and 1 <= result["gain"] <= 65535
    # 1 s pre-read for the gain, then 0.1 s move + 25 flashes of 10 ms per well.
    assert clock.now() == pytest.approx(1.0 + 4 * 0.35)
    assert reader.sim_fluorescence_last_gain == result["gain"]
    # Passing the reported gain makes a later read comparable, and saves the pre-read.
    started = clock.now()
    again = await reader.invoke(
        "read_fluorescence",
        {"excitation_nm": 485, "emission_nm": 525, "wells": wells, "gain": result["gain"]},
    )
    assert clock.now() - started == pytest.approx(4 * 0.35)
    for well in wells:
        assert again["fluorescence_rfu"][well] == pytest.approx(values[well], rel=0.05)
    # A detector with a lower ceiling keeps to it, also when the reader chooses.
    limited, _ = await _make(_FlReader, fluorescence_max_gain=10)
    capped = await limited.invoke(
        "read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "wells": ["H12"]}
    )
    assert capped["gain"] == 10


async def test_fluorescence_scales_with_gain_and_saturates_as_null() -> None:
    reader, clock = await _make(_FlReader, fluorescence_bleach_per_flash=0.0)
    reader.sim_fluorescence_dye[0][0] = 60_000.0
    params = {"excitation_nm": 485, "emission_nm": 525, "wells": ["A1"]}
    low = await reader.invoke("read_fluorescence", {**params, "gain": 50})
    high = await reader.invoke("read_fluorescence", {**params, "gain": 100})
    assert low["gain"] == 50 and high["gain"] == 100
    assert high["fluorescence_rfu"]["A1"] == pytest.approx(2 * low["fluorescence_rfu"]["A1"], rel=0.02)
    saturated = await reader.invoke("read_fluorescence", {**params, "gain": 250})
    assert saturated["fluorescence_rfu"]["A1"] is None
    assert clock.now() == pytest.approx(3 * 0.35)  # no pre-read when the gain is given


async def test_fluorescence_refuses_wavelengths_too_close_and_gain_too_high() -> None:
    reader, clock = await _make(_FlReader, fluorescence_max_gain=255)
    for params in (
        {"excitation_nm": 485, "emission_nm": 495},
        {"excitation_nm": 485, "emission_nm": 480},
        {"excitation_nm": 485, "emission_nm": 525, "gain": 300},
        {"excitation_nm": 485, "emission_nm": 525, "wells": ["A13"]},
    ):
        with pytest.raises(InvalidParametersError) as refusal:
            await reader.precheck("read_fluorescence", params)
        assert refusal.value.hint
        with pytest.raises(InvalidParametersError):
            await reader.invoke("read_fluorescence", params)
    await reader.precheck("read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "gain": 255})
    await reader.precheck("read_fluorescence", {"excitation_nm": 485, "emission_nm": 505})  # 20 nm apart
    reader.sim_reader_plate_present = False
    with pytest.raises(InterlockError):
        await reader.precheck("read_fluorescence", {"excitation_nm": 485, "emission_nm": 525})
    with pytest.raises(InterlockError):
        await reader.invoke("read_fluorescence", {"excitation_nm": 485, "emission_nm": 525})
    assert clock.now() == 0.0
    assert all(left == 1.0 for row in reader.sim_fluorescence_left for left in row)  # nothing was lit
    # Where no option names the detector's ceiling, the gain scale is the published one and no more.
    plain, _ = await _make(_FlReader)
    params = {"excitation_nm": 485, "emission_nm": 525, "gain": 300, "wells": ["A1"]}
    await plain.precheck("read_fluorescence", params)
    assert (await plain.invoke("read_fluorescence", params))["gain"] == 300


async def test_fluorescence_spectral_and_optical_dependence() -> None:
    reader, _ = await _make(_FlReader, fluorescence_bleach_per_flash=0.0)
    reader.sim_fluorescence_dye[0][0] = 30_000.0
    base = {"wells": ["A1"], "gain": 100}

    async def rfu(**params: Any) -> float:
        result = await reader.invoke("read_fluorescence", {**base, **params})
        value = result["fluorescence_rfu"]["A1"]
        assert value is not None
        return float(value)

    on_peak = await rfu(excitation_nm=490, emission_nm=515)
    off_band = await rfu(excitation_nm=600, emission_nm=650)
    anti_stokes = await rfu(excitation_nm=540, emission_nm=490)
    bottom = await rfu(excitation_nm=490, emission_nm=515, optics="bottom")
    defocused = await rfu(excitation_nm=490, emission_nm=515, focal_height_mm=2.0)
    assert on_peak > 20_000
    assert off_band < 200 and anti_stokes < 200  # background only
    assert bottom == pytest.approx(0.7 * on_peak, rel=0.05)
    assert defocused < 0.3 * on_peak


async def test_fluorescence_bleaches_a_little_with_every_read() -> None:
    reader, _ = await _make(_FlReader, fluorescence_bleach_per_flash=0.002)
    reader.sim_fluorescence_dye[0][0] = 30_000.0
    params = {"excitation_nm": 490, "emission_nm": 515, "wells": ["A1"], "gain": 100}
    values = [(await reader.invoke("read_fluorescence", params))["fluorescence_rfu"]["A1"] for _ in range(4)]
    assert values == sorted(values, reverse=True)
    assert reader.sim_fluorescence_left[0][0] == pytest.approx((1 - 0.05) ** 4)
    assert reader.sim_fluorescence_left[0][1] == 1.0  # wells that were not read keep their dye


async def test_fluorescence_cancelled_read_returns_nothing_and_bleached_only_the_wells_it_got_to() -> None:
    clock = _SteppedClock()
    reader = await _on(_FlReader, clock, fluorescence_bleach_per_flash=0.002)
    params = {"excitation_nm": 490, "emission_nm": 515, "gain": 100}
    task = await _start(reader.invoke("read_fluorescence", params))
    await clock.run(3 * 0.35 + 0.1)  # three wells read, the fourth in the beam
    await _cancel(task)
    assert reader.sim_fluorescence_last_gain is None
    assert reader.sim_reader_plate_present
    assert reader.sim_fluorescence_left[0][:4] == [pytest.approx(0.95)] * 3 + [1.0]
    # The automatic gain is a pre-read that can be cancelled like the read itself.
    task = await _start(reader.invoke("read_fluorescence", {"excitation_nm": 490, "emission_nm": 515}))
    await clock.run(0.5)
    await _cancel(task)
    assert reader.sim_fluorescence_left[0][:4] == [pytest.approx(0.95)] * 3 + [1.0]


async def test_fluorescence_is_deterministic_for_a_seed() -> None:
    params = {"excitation_nm": 485, "emission_nm": 525, "wells": ["A1", "D4", "H12"]}
    one, _ = await _make(_FlReader, seed=5)
    two, _ = await _make(_FlReader, seed=5)
    assert await one.invoke("read_fluorescence", params) == await two.invoke("read_fluorescence", params)


# -- luminescence ------------------------------------------------------------------


async def test_luminescence_read_lasts_the_integration_time_per_well() -> None:
    reader, clock = await _make(_LumReader)
    result = await reader.invoke(
        "read_luminescence", {"integration_time_s": 2.0, "wells": ["A1", "B1", "C1"]}
    )
    assert clock.now() == pytest.approx(3 * (0.1 + 2.0))
    assert result["integration_time_s"] == 2.0
    assert list(result["luminescence_rlu"]) == ["A1", "B1", "C1"]


async def test_luminescence_grows_with_integration_time_and_fades_with_the_glow() -> None:
    reader, clock = await _make(_LumReader, luminescence_half_life_s=600.0)
    reader.sim_luminescence_rate_cps[0][0] = 1.0e6
    one = (await reader.invoke("read_luminescence", {"integration_time_s": 1.0, "wells": ["A1"]}))[
        "luminescence_rlu"
    ]["A1"]
    four = (await reader.invoke("read_luminescence", {"integration_time_s": 4.0, "wells": ["A1"]}))[
        "luminescence_rlu"
    ]["A1"]
    assert one is not None and four is not None
    assert four == pytest.approx(4 * one, rel=0.02)
    clock.advance(600.0 - clock.now())
    later = (await reader.invoke("read_luminescence", {"integration_time_s": 1.0, "wells": ["A1"]}))[
        "luminescence_rlu"
    ]["A1"]
    assert later == pytest.approx(one / 2, rel=0.02)


async def test_luminescence_wells_read_last_are_dimmer_in_a_fast_fading_reaction() -> None:
    reader, _ = await _make(_LumReader, luminescence_half_life_s=10.0)
    for row in reader.sim_luminescence_rate_cps[:8]:
        row[0] = 1.0e6  # the same reaction in every well of column 1
    wells = [f"{r}1" for r in "ABCDEFGH"]
    values = (await reader.invoke("read_luminescence", {"integration_time_s": 2.0, "wells": wells}))[
        "luminescence_rlu"
    ]
    readings = [values[w] for w in wells]
    assert all(v is not None for v in readings)
    assert readings == sorted(readings, reverse=True)
    # Each well starts 2.1 s after the one before: seven steps of the 10 s half-life apart.
    assert readings[-1] / readings[0] == pytest.approx(0.5 ** (7 * 2.1 / 10), rel=0.03)


async def test_luminescence_saturation_is_null_and_dark_wells_read_dark_counts() -> None:
    reader, _ = await _make(_LumReader)
    reader.sim_luminescence_rate_cps[0][0] = 1.0e7
    reader.sim_luminescence_rate_cps[0][1] = 0.0
    result = await reader.invoke("read_luminescence", {"integration_time_s": 20.0, "wells": ["A1", "A2"]})
    assert result["luminescence_rlu"]["A1"] is None
    assert result["luminescence_rlu"]["A2"] == pytest.approx(20 * 20.0, abs=5 * math.sqrt(400))
    shorter = await reader.invoke("read_luminescence", {"integration_time_s": 1.0, "wells": ["A1"]})
    assert shorter["luminescence_rlu"]["A1"] is not None


async def test_luminescence_refusals() -> None:
    reader, clock = await _make(_LumReader)
    with pytest.raises(InvalidParametersError):
        await reader.precheck("read_luminescence", {"wells": ["Z1"]})
    with pytest.raises(InvalidParametersError):
        await reader.invoke("read_luminescence", {"plate_format": 6, "wells": ["A4"]})
    reader.sim_reader_plate_present = False
    with pytest.raises(InterlockError) as refusal:
        await reader.precheck("read_luminescence", {})
    assert refusal.value.hint
    with pytest.raises(InterlockError):
        await reader.invoke("read_luminescence", {})
    assert clock.now() == 0.0


async def test_luminescence_cancelled_read_returns_nothing_and_changes_nothing() -> None:
    clock = _SteppedClock()
    reader = await _on(_LumReader, clock, luminescence_half_life_s=600.0)
    reader.sim_luminescence_rate_cps[0][0] = 1.0e6
    task = await _start(reader.invoke("read_luminescence", {"integration_time_s": 5.0}))
    await clock.run(12.0)  # in the third well
    await _cancel(task)
    assert reader.sim_reader_plate_present
    # Reading shines nothing on the wells: only time has passed for the glow.
    await clock.run(600.0 - 12.0 - 0.1)
    later = await _start(reader.invoke("read_luminescence", {"integration_time_s": 1.0, "wells": ["A1"]}))
    await clock.run(1.1)
    value = _outcome(later)["luminescence_rlu"]["A1"]
    assert value == pytest.approx(0.5e6, rel=0.01)  # one half-life after the substrate went in


async def test_luminescence_values_depend_on_when_the_read_started_not_on_when_its_timers_fired() -> None:
    # The same eight reactions, read 2.1 s apart, fading with a half-life of 60 s: the last is at
    # 0.5 ** (7 * 2.1 / 60) of the first - also when every timer fires 30 simulated seconds late,
    # as it does at a large time_scale.  (Taking "now" at wake-up instead made it 0.5 ** (7 * 32.1 / 60).)
    wells = [f"{row}1" for row in "ABCDEFGH"]
    for clock in (_ManualClock(), _LateClock(30.0)):
        reader = await _on(_LumReader, clock, luminescence_half_life_s=60.0)
        for row in reader.sim_luminescence_rate_cps[:8]:
            row[0] = 1.0e6
        values = (await reader.invoke("read_luminescence", {"integration_time_s": 2.0, "wells": wells}))[
            "luminescence_rlu"
        ]
        assert values["H1"] / values["A1"] == pytest.approx(0.5 ** (7 * 2.1 / 60), rel=0.01)


async def test_luminescence_is_deterministic_for_a_seed() -> None:
    params = {"wells": ["A1", "B2", "H12"]}
    one, _ = await _make(_LumReader, seed=9)
    two, _ = await _make(_LumReader, seed=9)
    assert await one.invoke("read_luminescence", params) == await two.invoke("read_luminescence", params)


# -- cuvette spectrophotometry -----------------------------------------------------


async def test_cuvette_lamp_warms_up_before_anything_is_measured() -> None:
    spectro, clock = await _make(_Spectro, cuvette_cold_start=True)
    assert await spectro.read("lamp_ready") is False
    for command, params in (
        ("measure_blank", {}),
        ("measure_absorbance", {"wavelengths_nm": [260]}),
        ("measure_spectrum", {"start_nm": 200, "end_nm": 300}),
    ):
        with pytest.raises(InterlockError, match="warming up"):
            await spectro.precheck(command, params)
        with pytest.raises(InterlockError, match="warming up"):
            await spectro.invoke(command, params)
    clock.advance(899.0)
    assert await spectro.read("lamp_ready") is False
    clock.advance(1.0)
    assert await spectro.read("lamp_ready") is True
    await spectro.invoke("measure_blank", {})


async def test_cuvette_blank_then_sample() -> None:
    spectro, clock = await _make(_Spectro)
    assert await spectro.read("lamp_ready") is True  # lit long before the session
    assert await spectro.read("cuvette_cell_count") == 8
    assert await spectro.read("path_length_mm") == 10.0
    spectro.sim_cuvette_sample_au[1] = 1.0
    unblanked = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [500, 260], "cell_index": 2})
    assert unblanked["blank_valid"] is False
    assert unblanked["wavelengths_nm"] == [500.0, 260.0]  # in the order asked
    started = clock.now()
    assert await spectro.invoke("measure_blank", {"cell_index": 1}) is None
    # The blank is a scan of the whole range, 190 to 1100 nm at 10 nm/s, plus a cell change.
    assert clock.now() - started == pytest.approx(1.0 + 91.0)
    blank = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [260, 500], "cell_index": 1})
    assert blank["blank_valid"] is True
    assert all(v is not None and abs(v) < 0.005 for v in blank["absorbance_au"])
    sample = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [500, 260], "cell_index": 2})
    assert sample["blank_valid"] is True
    a500, a260 = sample["absorbance_au"]
    assert a260 == pytest.approx(
        1.0
        + spectro.sim_cuvette_visible_ratio
        * math.exp(-0.5 * ((260 - spectro.sim_cuvette_visible_peak_nm) / 35) ** 2),
        abs=0.01,
    )
    assert a500 is not None and a260 is not None
    # Without a blank, the cell and the solvent are in the value.
    assert unblanked["absorbance_au"][1] == pytest.approx(a260 + 0.06, abs=0.01)


async def test_cuvette_a_blank_with_sample_in_the_beam_shifts_later_values() -> None:
    spectro, _ = await _make(_Spectro)
    spectro.sim_cuvette_sample_au[1] = 0.5
    await spectro.invoke("measure_blank", {"cell_index": 2})
    result = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [260], "cell_index": 1})
    assert result["absorbance_au"][0] == pytest.approx(-0.5, abs=0.01)


async def test_cuvette_spectrum_scan() -> None:
    spectro, clock = await _make(_Spectro)
    started = clock.now()
    result = await spectro.invoke("measure_spectrum", {"start_nm": 200, "end_nm": 300, "step_nm": 0.5})
    assert clock.now() - started == pytest.approx(10.0)
    assert len(result["wavelengths_nm"]) == 201
    assert result["wavelengths_nm"] == sorted(result["wavelengths_nm"])
    assert result["wavelengths_nm"][0] == 200.0 and result["wavelengths_nm"][-1] == 300.0
    assert len(result["absorbance_au"]) == 201
    assert result["blank_valid"] is False
    odd = await spectro.invoke("measure_spectrum", {"start_nm": 400, "end_nm": 410, "step_nm": 3})
    assert odd["wavelengths_nm"] == [400.0, 403.0, 406.0, 409.0]


async def test_cuvette_out_of_range_is_null() -> None:
    spectro, _ = await _make(_Spectro)
    spectro.sim_cuvette_sample_au[2] = 8.0
    result = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [260, 900], "cell_index": 3})
    assert result["absorbance_au"][0] is None
    assert result["absorbance_au"][1] is not None


async def test_cuvette_refusals() -> None:
    spectro, clock = await _make(_Spectro, cuvette_min_nm=190, cuvette_max_nm=1100)
    for command, params in (
        ("measure_spectrum", {"start_nm": 500, "end_nm": 500}),
        ("measure_spectrum", {"start_nm": 600, "end_nm": 500}),
        ("measure_spectrum", {"start_nm": 190, "end_nm": 1100, "step_nm": 0.05}),
        ("measure_spectrum", {"start_nm": 150, "end_nm": 500}),
        ("measure_spectrum", {"start_nm": 500, "end_nm": 1200}),
        ("measure_absorbance", {"wavelengths_nm": [260, 2000]}),
        ("measure_absorbance", {"wavelengths_nm": [260], "cell_index": 9}),
        ("measure_blank", {"cell_index": 9}),
    ):
        with pytest.raises(InvalidParametersError) as refusal:
            await spectro.precheck(command, params)
        assert refusal.value.hint
        with pytest.raises(InvalidParametersError):
            await spectro.invoke(command, params)
    assert clock.now() == 0.0
    assert spectro.sim_cuvette_cell_in_beam == 1 and spectro.sim_cuvette_blank_sample_au is None
    await spectro.precheck("measure_absorbance", {"wavelengths_nm": [190, 1100], "cell_index": 8})


async def test_cuvette_range_and_cell_count_come_from_the_options_or_else_from_what_is_published() -> None:
    # Without options the simulator adds no limits of its own: what the capability's parameters
    # take is measured (a generic twin is narrowed by its driver's limits, which the core enforces).
    spectro, _ = await _make(_Spectro)
    assert await spectro.read("cuvette_cell_count") == 8
    result = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [150, 2000], "cell_index": 8})
    assert result["absorbance_au"][1] == pytest.approx(0.06 + 0.0, abs=0.01)  # the cell alone, unblanked
    for command, params in (
        ("measure_spectrum", {"start_nm": 600, "end_nm": 500}),  # refused by every instrument
        ("measure_spectrum", {"start_nm": 100, "end_nm": 3500, "step_nm": 0.001}),  # millions of points
        ("measure_absorbance", {"wavelengths_nm": [260], "cell_index": 9}),
    ):
        with pytest.raises(InvalidParametersError):
            await spectro.precheck(command, params)
    small, _ = await _make(_Spectro, cuvette_cell_count=4, cuvette_min_nm=320)
    assert await small.read("cuvette_cell_count") == 4
    with pytest.raises(InvalidParametersError, match="cell position 5"):
        await small.invoke("measure_blank", {"cell_index": 5})
    with pytest.raises(InvalidParametersError, match="320 nm or above"):
        await small.invoke("measure_absorbance", {"wavelengths_nm": [260]})
    # A visible-range instrument blanks over its own range: 320 to 1100 nm at 10 nm/s.
    started = _state(small, "clock").now()
    await small.invoke("measure_blank", {})
    assert _state(small, "clock").now() - started == pytest.approx(78.0)


async def test_cuvette_cancelled_or_stopped_blank_keeps_the_previous_one_and_the_lamp_on() -> None:
    clock = _SteppedClock()
    spectro = await _on(_Spectro, clock)
    spectro.sim_cuvette_sample_au[1] = 0.7
    spectro.sim_cuvette_blank_sample_au = 0.0  # a current blank from cell 1
    task = await _start(spectro.invoke("measure_blank", {"cell_index": 2}))
    await clock.run(91.5)  # half a second before it would have been stored
    await _cancel(task)
    assert spectro.sim_cuvette_blank_sample_au == 0.0
    task = await _start(spectro.invoke("measure_blank", {"cell_index": 2}))
    await clock.run(50.0)
    await spectro.stop()
    await clock.run(1.0)
    with pytest.raises(CommandStoppedError, match=r"stopped at \d+ nm of the blank scan from 190 to 1100 nm"):
        _outcome(task)
    assert spectro.sim_cuvette_blank_sample_au == 0.0
    task = await _start(spectro.invoke("measure_spectrum", {"start_nm": 200, "end_nm": 900}))
    await clock.run(10.0)
    await spectro.stop()
    await clock.run(1.0)
    with pytest.raises(
        CommandStoppedError, match=r"stopped at \d+ nm of the spectrum scan from 200 to 900 nm"
    ):
        _outcome(task)
    task = await _start(spectro.invoke("measure_spectrum", {"start_nm": 200, "end_nm": 900}))
    await clock.run(30.0)
    await _cancel(task)
    await spectro.stop()
    assert await spectro.read("lamp_ready") is True
    # The old blank still serves: cell 2 reads its sample against the solvent in cell 1.
    done = await _start(spectro.invoke("measure_absorbance", {"wavelengths_nm": [260], "cell_index": 2}))
    await clock.run(1.0 + 0.5)  # the scan had brought cell 1 back into the beam
    result = _outcome(done)
    assert result["blank_valid"] is True
    assert result["absorbance_au"][0] == pytest.approx(0.7, abs=0.02)


async def test_cuvette_a_blank_that_let_no_light_through_is_no_reference() -> None:
    spectro, _ = await _make(_Spectro)
    spectro.sim_cuvette_sample_au[1] = 8.0  # far beyond the photometric range at 260 nm
    spectro.sim_cuvette_visible_ratio = 0.0
    await spectro.invoke("measure_blank", {"cell_index": 2})
    result = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [260, 900], "cell_index": 1})
    assert result["blank_valid"] is True
    assert result["absorbance_au"][0] is None  # not minus eight, and not a clipped number
    assert result["absorbance_au"][1] == pytest.approx(0.0, abs=0.005)


async def test_cuvette_blank_survives_a_reconnect_but_not_a_restart() -> None:
    spectro, _ = await _make(_Spectro)
    await spectro.invoke("measure_blank", {})
    await spectro.disconnect()
    await spectro.connect()
    result = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [260]})
    assert result["blank_valid"] is True
    restarted, _ = await _make(_Spectro)
    assert (await restarted.invoke("measure_absorbance", {"wavelengths_nm": [260]}))["blank_valid"] is False


async def test_cuvette_is_deterministic_for_a_seed() -> None:
    params = {"start_nm": 220, "end_nm": 700, "step_nm": 20, "cell_index": 3}
    one, _ = await _make(_Spectro, seed=2)
    two, _ = await _make(_Spectro, seed=2)
    assert await one.invoke("measure_spectrum", params) == await two.invoke("measure_spectrum", params)


# -- imaging ------------------------------------------------------------------------


async def test_imaging_capture_with_defaults() -> None:
    imager, clock = await _make(_Imager)
    assert await imager.read("optical_channels") == ["brightfield", "dapi", "gfp", "rfp"]
    assert await imager.read("objectives") == ["4x", "10x", "20x", "40x"]
    result = await imager.invoke("capture_image", {})
    assert result["artifact_uri"].startswith("sim://dev/images/")
    assert (result["width_px"], result["height_px"]) == (2048, 1536)
    assert result["pixel_size_um"] == pytest.approx(3.45 / 4)
    assert result["exposure_s"] == 0.005  # chosen by the instrument for brightfield
    assert clock.now() == pytest.approx(0.2 + 0.005 + 0.1)  # metering, exposure, storing
    assert not imager.sim_imaging_shutter_open and not imager.sim_imaging_illumination_on
    assert len(imager.sim_imaging_images) == 1
    assert imager.sim_imaging_images[0]["uri"] == result["artifact_uri"]


async def test_imaging_moves_changes_and_focuses_before_the_exposure_and_keeps_settings() -> None:
    imager, clock = await _make(_Imager)
    result = await imager.invoke(
        "capture_image",
        {
            "well": "C5",
            "objective": "20x",
            "optical_channel": "gfp",
            "autofocus": True,
            "exposure_s": 0.5,
            "gain": 4,
        },
    )
    assert imager.sim_imaging_well == "C5"
    assert imager.sim_imaging_objective == "20x" and imager.sim_imaging_channel == "gfp"
    assert imager.sim_imaging_focus_z_mm == pytest.approx(
        imager.sim_imaging_best_focus_mm("20x", "C5"), abs=1e-3
    )
    assert result["exposure_s"] == 0.5
    assert result["pixel_size_um"] == pytest.approx(3.45 / 20)
    record = imager.sim_imaging_images[-1]
    assert record["in_focus"] and record["well"] == "C5" and record["gain"] == 4
    travel = 9.0 * math.hypot(2, 4) / 25.0 + 0.2
    focus = abs(imager.sim_imaging_focus_z_mm) / 2.0
    assert clock.now() == pytest.approx(travel + 2.0 + 0.3 + focus + 1.5 + 0.5 + 0.1, abs=1e-3)
    # What is left out stays as it is.
    started = clock.now()
    await imager.invoke("capture_image", {"exposure_s": 0.5})
    assert clock.now() - started == pytest.approx(0.5 + 0.1)
    record = imager.sim_imaging_images[-1]
    assert (record["well"], record["objective"], record["channel"]) == ("C5", "20x", "gfp")
    assert record["in_focus"]
    # A fluorescence channel without an exposure gets the instrument's choice.
    assert (await imager.invoke("capture_image", {}))["exposure_s"] == 0.1


async def test_imaging_a_focus_without_autofocus_can_be_out_of_focus() -> None:
    imager, _ = await _make(_Imager)
    await imager.invoke("capture_image", {"objective": "40x", "well": "A1", "focus_z_mm": 0.0})
    assert imager.sim_imaging_images[-1]["in_focus"] is False
    await imager.invoke("capture_image", {"autofocus": True, "focus_z_mm": 7.0})
    assert imager.sim_imaging_images[-1]["in_focus"] is True


async def test_imaging_refusals() -> None:
    imager, clock = await _make(_Imager)
    imager.sim_imaging_tilt_mm = (0.0, 0.0)  # a flat plate, its bottom at 10 mm
    for params in (
        {"optical_channel": "cy5"},
        {"objective": "100x"},
        {"well": "H13"},
        {"focus_z_mm": 9.95},
        {"focus_z_mm": 50.0, "objective": "4x"},
    ):
        with pytest.raises(InvalidParametersError):
            await imager.precheck("capture_image", params)
        with pytest.raises(InvalidParametersError):
            await imager.invoke("capture_image", params)
    imager.sim_reader_plate_present = False
    with pytest.raises(InterlockError):
        await imager.precheck("capture_image", {"well": "A1"})
    with pytest.raises(InterlockError):
        await imager.invoke("capture_image", {"well": "A1"})
    assert clock.now() == 0.0
    assert imager.sim_imaging_images == []
    await imager.invoke("capture_image", {"focus_z_mm": 9.85})  # close, but clear of the plate


async def test_imaging_cancel_during_exposure_closes_the_shutter_and_stores_nothing() -> None:
    clock = _SteppedClock()
    imager = await _on(_Imager, clock)
    task = await _start(imager.invoke("capture_image", {"exposure_s": 60.0}))
    await clock.run(30.0)
    assert imager.sim_imaging_shutter_open and imager.sim_imaging_illumination_on
    await _cancel(task)
    assert not _state(imager, "sim_imaging_shutter_open")
    assert not _state(imager, "sim_imaging_illumination_on")
    assert imager.sim_imaging_images == []
    # The light is on for the exposure only: not while metering, not while the image is stored.
    task = await _start(imager.invoke("capture_image", {}))
    assert not _state(imager, "sim_imaging_illumination_on")  # metering
    await clock.run(0.2 + 0.005 + 0.05)
    assert not _state(imager, "sim_imaging_illumination_on")  # storing
    await clock.run(0.05)
    assert _outcome(task)["exposure_s"] == 0.005


async def test_imaging_stop_acquisition_halts_the_stage_and_fails_the_capture() -> None:
    clock = _SteppedClock()
    imager = await _on(_Imager, clock, imaging_stage_mm_s=1.0)
    await imager.precheck("stop_acquisition", {})
    task = await _start(imager.invoke("capture_image", {"well": "H12"}))  # two minutes of travel
    await clock.run(60.0)
    assert imager.sim_imaging_stage_moving
    await imager.invoke("stop_acquisition", {})
    assert not _state(imager, "sim_imaging_stage_moving")
    assert imager.sim_imaging_well is None  # stopped between wells
    await clock.run(1.0)
    with pytest.raises(CommandStoppedError, match="stopped"):
        _outcome(task)
    assert not imager.sim_imaging_shutter_open and not imager.sim_imaging_illumination_on
    assert imager.sim_imaging_images == []
    await imager.invoke("stop_acquisition", {})  # idempotent
    await imager.stop()
    await imager.stop()
    assert _state(imager, "sim_imaging_well") is None


async def test_imaging_a_second_capture_takes_over_and_the_first_leaves_its_light_alone() -> None:
    clock = _SteppedClock()
    imager = await _on(_Imager, clock)
    first = await _start(imager.invoke("capture_image", {"exposure_s": 100.0}))
    await clock.run(10.5)
    second = await _start(imager.invoke("capture_image", {"exposure_s": 50.0, "optical_channel": "gfp"}))
    await clock.run(1.0)  # the filter is in place, the second exposure has begun, the first has failed
    with pytest.raises(CommandStoppedError, match="stopped"):
        _outcome(first)
    assert imager.sim_imaging_shutter_open and imager.sim_imaging_illumination_on
    await clock.run(50.0)
    assert _outcome(second)["exposure_s"] == 50.0
    assert [image["channel"] for image in imager.sim_imaging_images] == ["gfp"]
    assert not _state(imager, "sim_imaging_shutter_open")


async def test_imaging_cancel_during_stage_travel_stops_the_stage() -> None:
    clock = _SteppedClock()
    imager = await _on(_Imager, clock, imaging_stage_mm_s=1.0)
    task = await _start(imager.invoke("capture_image", {"well": "H12"}))
    await clock.run(60.0)
    await _cancel(task)
    assert not imager.sim_imaging_stage_moving and imager.sim_imaging_well is None
    assert imager.sim_imaging_images == []


async def test_imaging_a_focus_move_that_is_cut_short_leaves_the_drive_where_it_had_got_to() -> None:
    clock = _SteppedClock()
    imager = await _on(_Imager, clock)
    task = await _start(imager.invoke("capture_image", {"focus_z_mm": -90.0}))  # 45 s at 2 mm/s
    await clock.run(20.0)
    await _cancel(task)
    assert imager.sim_imaging_focus_z_mm == pytest.approx(-40.0, abs=0.01)  # not 0, and not -90
    assert imager.sim_imaging_focus_move is None
    task = await _start(imager.invoke("capture_image", {"focus_z_mm": 0.0}))  # 20 s back up
    await clock.run(5.0)
    await imager.invoke("stop_acquisition", {})
    assert _state(imager, "sim_imaging_focus_z_mm") == pytest.approx(-30.0, abs=0.01)
    await clock.run(1.0)
    with pytest.raises(CommandStoppedError, match="stopped"):
        _outcome(task)
    assert _state(imager, "sim_imaging_focus_z_mm") == pytest.approx(-30.0, abs=0.01)
    # The next capture starts from there: 15 s to the top, then the exposure.
    task = await _start(imager.invoke("capture_image", {"focus_z_mm": 0.0, "exposure_s": 1.0}))
    await clock.run(15.0 + 1.0 + 0.1)
    assert _outcome(task)["exposure_s"] == 1.0
    assert _state(imager, "sim_imaging_focus_z_mm") == 0.0


async def test_d9_what_is_in_place_can_be_read_before_a_capture_keeps_it() -> None:
    """'Omit to keep the current one' is a choice a caller can make only if it can read the current one."""
    from labmux.sim.instruments import SimImager

    assert {"current_optical_channel", "current_objective", "focus_z_mm", "stage_well"} <= set(
        SimImager("i", options={"time_scale": 1000}).properties
    )
    imager, _ = await _make(_Imager)
    assert await imager.read("current_optical_channel") == "brightfield"
    assert await imager.read("current_objective") == "4x"
    assert await imager.read("stage_well") is None  # home
    assert await imager.read("focus_z_mm") == 0.0
    await imager.invoke("capture_image", {"well": "C5", "objective": "20x", "optical_channel": "gfp"})
    assert await imager.read("current_optical_channel") == "gfp"
    assert await imager.read("current_objective") == "20x"
    assert await imager.read("stage_well") == "C5"
    record = (await imager.invoke("capture_image", {}), imager.sim_imaging_images[-1])[1]
    assert (record["channel"], record["objective"], record["well"]) == ("gfp", "20x", "C5")  # as read
    clock = _SteppedClock()
    moving = await _on(_Imager, clock)
    task = await _start(moving.invoke("capture_image", {"focus_z_mm": -20.0}))  # 10 s at 2 mm/s
    await clock.run(5.0)
    assert await moving.read("focus_z_mm") == pytest.approx(-10.0, abs=0.01)  # where it has got to
    await _cancel(task)


async def test_imaging_the_collision_check_and_autofocus_follow_the_tilt_of_the_plate() -> None:
    imager, _ = await _make(_Imager, plate_format=1536)
    imager.sim_imaging_tilt_mm = (-0.01, 0.0)  # the bottom drops 10 um per column: 0.47 mm at column 48
    assert imager.sim_imaging_best_focus_mm("4x", "A48") == pytest.approx(10.0 - 0.47 - 17.0)
    # 9.85 mm is clear of the plate at A1 and inside it at A48 - and the stage may go there next.
    for params in ({"well": "A48", "focus_z_mm": 9.85}, {"focus_z_mm": 9.85}, {"focus_z_mm": 9.44}):
        with pytest.raises(InvalidParametersError, match="into the plate"):
            await imager.precheck("capture_image", params)
        with pytest.raises(InvalidParametersError, match="into the plate"):
            await imager.invoke("capture_image", params)
    await imager.invoke("capture_image", {"well": "A48", "focus_z_mm": 9.42})
    # Autofocus finds each well's own focus; a 40x objective does not forgive 0.47 mm.
    await imager.invoke("capture_image", {"well": "A1", "objective": "40x", "autofocus": True})
    at_a1 = imager.sim_imaging_focus_z_mm
    await imager.invoke("capture_image", {"well": "A48", "autofocus": True})
    assert at_a1 - imager.sim_imaging_focus_z_mm == pytest.approx(0.47, abs=1e-3)
    assert [image["in_focus"] for image in imager.sim_imaging_images[-2:]] == [True, True]
    await imager.invoke("capture_image", {"well": "A1"})  # back, without focusing again
    assert imager.sim_imaging_images[-1]["in_focus"] is False
    # A plate that rises towards column 48 limits nothing below its lowest corner, at A1.
    imager.sim_imaging_tilt_mm = (0.01, 0.0)
    await imager.precheck("capture_image", {"well": "A48", "focus_z_mm": 9.9})


async def test_odd_options_do_not_crash_the_models() -> None:
    reader, _ = await _make(_AbsReader, absorbance_flash_count=0)
    result = await reader.invoke("read_absorbance", {"wavelengths_nm": [600], "wells": ["A1"]})
    assert result["readings"][0]["absorbance_au"]["A1"] is not None
    fl_reader, _ = await _make(_FlReader, fluorescence_flash_count=0)
    await fl_reader.invoke("read_fluorescence", {"excitation_nm": 485, "emission_nm": 525, "wells": ["A1"]})
    flash, _ = await _make(_LumReader, luminescence_half_life_s=0)
    gone = await flash.invoke("read_luminescence", {"wells": ["A1"]})
    assert gone["luminescence_rlu"]["A1"] == pytest.approx(20.0, abs=5 * math.sqrt(20.0))  # dark counts
    steady, _ = await _make(_LumReader, luminescence_half_life_s=1e18, luminescence_dark_cps=0.0)
    steady.sim_luminescence_rate_cps[0][0] = 1.0e6
    # A glow that does not fade: rate times integration time, exactly.
    assert steady.sim_luminescence_true_counts("A1", 500.0, 0.01) == pytest.approx(1.0e4, rel=1e-9)
    imager, _ = await _make(_Imager, imaging_channels=["bf"], imaging_objectives={"63x oil": 0.19})
    assert await imager.read("optical_channels") == ["bf"]
    assert await imager.read("objectives") == ["63x oil"]
    image = await imager.invoke("capture_image", {"autofocus": True})
    assert image["pixel_size_um"] == pytest.approx(3.45 / 63, abs=1e-4)
    assert imager.sim_imaging_images[-1]["in_focus"]


async def test_imaging_is_deterministic_for_a_seed() -> None:
    one, _ = await _make(_Imager, seed=4)
    two, _ = await _make(_Imager, seed=4)
    params = {"well": "D7", "objective": "40x", "autofocus": True}
    assert await one.invoke("capture_image", params) == await two.invoke("capture_image", params)
    assert one.sim_imaging_focus_z_mm == two.sim_imaging_focus_z_mm


# -- regressions found in review ----------------------------------------------------


async def test_a_well_listed_twice_is_read_once() -> None:
    # "Wells to read; a well listed twice is read once." - once in time, and once in bleaching.
    absorbance, clock = await _make(_AbsReader)
    result = await absorbance.invoke(
        "read_absorbance", {"wavelengths_nm": [450], "wells": ["B2", "A1", "B2"]}
    )
    assert list(result["readings"][0]["absorbance_au"]) == ["B2", "A1"]
    assert clock.now() == pytest.approx(0.5 + 2 * 0.35)

    fluorescence, clock = await _make(_FlReader, fluorescence_bleach_per_flash=0.002)
    params = {"excitation_nm": 490, "emission_nm": 515, "gain": 100, "wells": ["A1", "A1", "A1"]}
    result_fl = await fluorescence.invoke("read_fluorescence", params)
    assert list(result_fl["fluorescence_rfu"]) == ["A1"]
    assert clock.now() == pytest.approx(0.35)
    assert fluorescence.sim_fluorescence_left[0][0] == pytest.approx(0.95)  # one read's bleaching

    luminescence, clock = await _make(_LumReader)
    result_lum = await luminescence.invoke(
        "read_luminescence", {"integration_time_s": 2.0, "wells": ["C3", "C3"]}
    )
    assert list(result_lum["luminescence_rlu"]) == ["C3"]
    assert clock.now() == pytest.approx(0.1 + 2.0)


async def test_cuvette_values_follow_the_path_length_they_refer_to() -> None:
    # path_length_mm: "Light path through the sample that the absorbance values refer to".
    values = {}
    for path_mm in (10.0, 2.0):
        spectro, _ = await _make(_Spectro, cuvette_path_length_mm=path_mm, cuvette_noise_au=0.0)
        assert await spectro.read("path_length_mm") == path_mm
        spectro.sim_cuvette_sample_au[1] = 1.0
        await spectro.invoke("measure_blank", {"cell_index": 1})
        spectrum = await spectro.invoke("measure_absorbance", {"wavelengths_nm": [260], "cell_index": 2})
        values[path_mm] = spectrum["absorbance_au"][0]
    assert values[10.0] is not None and values[2.0] is not None
    assert values[2.0] == pytest.approx(values[10.0] * 0.2, rel=1e-3)  # Beer-Lambert


async def test_imaging_autofocus_never_drives_the_lens_into_the_plate_and_needs_a_plate() -> None:
    # An objective whose focus lies closer to the plate than the safe clearance.
    imager, clock = await _make(_Imager, imaging_objectives={"10x": 10.0, "100x": 0.05})
    await imager.invoke("capture_image", {"objective": "100x", "well": "H12", "autofocus": True})
    assert imager.sim_imaging_focus_z_mm <= imager._sim_imaging_focus_limit() + 1e-9
    assert imager.sim_imaging_images[-1]["in_focus"] is False
    # Nothing to focus on: refused before anything moves, in precheck and in the command.
    imager.sim_reader_plate_present = False
    started, images = clock.now(), len(imager.sim_imaging_images)
    with pytest.raises(InterlockError) as refusal:
        await imager.precheck("capture_image", {"autofocus": True})
    assert refusal.value.hint
    with pytest.raises(InterlockError):
        await imager.invoke("capture_image", {"autofocus": True})
    assert clock.now() == started and len(imager.sim_imaging_images) == images
    await imager.invoke("capture_image", {})  # without autofocus the stage can still be imaged


async def test_imaging_reports_the_gain_it_used() -> None:
    imager, _ = await _make(_Imager)
    assert (await imager.invoke("capture_image", {"gain": 4}))["gain"] == 4.0
    assert (await imager.invoke("capture_image", {}))["gain"] == 1.0  # the instrument's default


async def test_d12_the_simulators_share_one_reading_of_the_drivers_declaration() -> None:
    """One helper for every simulator, and a lab's narrowing never changes the simulated instrument."""
    import ast
    from pathlib import Path

    import labmux.sim
    from labmux.sim.limits import driver_param

    folder = Path(labmux.sim.__file__).parent
    copies = [
        f"{path.name}:{node.name}"
        for path in sorted(folder.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and node.name in ("_driver_limit", "_published")
    ]
    assert copies == []
    imager, _ = await _make(_Imager)
    before = driver_param(imager, "capture_image", "focus_z_mm")
    limit = imager._sim_imaging_focus_limit()
    # A site caps the focus drive lower for safety: callers are held to it, the plate does not move.
    imager.apply_overrides(limits={"capture_image": {"focus_z_mm": {"max": -1.0}}}, source="configuration")
    published = imager.commands["capture_image"].params["properties"]["focus_z_mm"]
    assert -1.0 in [branch.get("maximum") for branch in (published, *published.get("anyOf", ()))]
    assert driver_param(imager, "capture_image", "focus_z_mm") == before
    assert imager._sim_imaging_focus_limit() == limit
