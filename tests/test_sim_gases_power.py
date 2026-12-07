"""Tests of the simulated pressure, gas flow, power supply, signal I/O, stored-program and raw
passthrough mixins.

Most tests replace the device's clock by :class:`_ManualClock`, whose time
moves only when something sleeps on it or the test advances it: a curve can
then be checked against its closed form at exact simulated times, a waiting
command can be stepped one sleep at a time, and nothing depends on how fast
the machine running the tests happens to be.  A few tests run on the device's
own clock with a large ``time_scale``, to show that real (scaled) time gives
the same results; they compare against the simulated clock, never against
wall time.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import math
import statistics
from typing import Any, Literal, TypeVar

import pytest
from pydantic import ConfigDict

from conftest import Approver
from labmux import CallContext, JobState, Lab
from labmux.capabilities.gas_flow_control import GasFlowControl
from labmux.capabilities.power_supply import PowerSupply
from labmux.capabilities.pressure import PressureControl, PressureSensing
from labmux.capabilities.program_run import ProgramInfo, ProgramResult, ProgramRun, Sample
from labmux.capabilities.raw_command import RawCommand, RawResponse
from labmux.capabilities.signal_io import IoChannel, SignalIo
from labmux.capability import capability_spec, class_interface
from labmux.device import Device
from labmux.errors import (
    CommandStoppedError,
    CommandTimeoutError,
    ConfigurationError,
    DeviceBusyError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
    LabmuxError,
    UnknownCommandError,
)
from labmux.events import Event
from labmux.registry import Registry
from labmux.sim.base import SimClock, SimDevice, SimOptions
from labmux.sim.gas_flow_control import SimGasFlowControl
from labmux.sim.power_supply import SimPowerSupply
from labmux.sim.pressure import SimPressureControl, SimPressureSensing
from labmux.sim.program_run import SimProgramRun
from labmux.sim.raw_command import SimRawCommand
from labmux.sim.signal_io import SimSignalIo
from labmux.sim.twin import build_twin
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio

AMBIENT = 1013.25

#: Capability id -> the mixin that simulates it (what generic twins are built from).
_SIMULATORS: dict[str, type] = {
    "pressure_sensing": SimPressureSensing,
    "pressure_control": SimPressureControl,
    "gas_flow_control": SimGasFlowControl,
    "power_supply": SimPowerSupply,
    "signal_io": SimSignalIo,
    "program_run": SimProgramRun,
    "raw_command": SimRawCommand,
}

#: Mixin -> (the capability it implements, the prefix its private helpers carry).
_MIXINS: dict[type, tuple[type, str]] = {
    SimPressureSensing: (PressureSensing, "_sim_pressure_"),
    SimPressureControl: (PressureControl, "_sim_pressure_"),
    SimGasFlowControl: (GasFlowControl, "_sim_mfc_"),
    SimPowerSupply: (PowerSupply, "_sim_psu_"),
    SimSignalIo: (SignalIo, "_sim_io_"),
    SimProgramRun: (ProgramRun, "_sim_program_"),
    SimRawCommand: (RawCommand, "_sim_raw_"),
}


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


class _Options(SimOptions):
    """SimOptions that also accept the mixins' tunables."""

    model_config = ConfigDict(extra="allow")


class _Bare(SimDevice):
    """A simulated device without any capability: what every simulated device has anyway."""

    driver = "test.bare"


class _Gauge(SimPressureSensing, SimDevice):
    """Test vacuum gauge."""

    driver = "test.gauge"
    Options = _Options


class _Controller(SimPressureControl, SimDevice):
    """Test vacuum controller."""

    driver = "test.pressure_controller"
    Options = _Options


class _Mfc(SimGasFlowControl, SimDevice):
    """Test mass flow controller."""

    driver = "test.mfc"
    Options = _Options


class _Psu(SimPowerSupply, SimDevice):
    """Test power supply."""

    driver = "test.psu"
    Options = _Options


class _Daq(SimSignalIo, SimDevice):
    """Test DAQ."""

    driver = "test.daq"
    Options = _Options


class _Washer(SimProgramRun, SimDevice):
    """Test instrument with stored programs."""

    driver = "test.washer"
    Options = _Options


class _Scpi(SimRawCommand, SimDevice):
    """Test SCPI instrument."""

    driver = "test.scpi"
    Options = _Options


class _Everything(
    SimPressureControl,
    SimGasFlowControl,
    SimPowerSupply,
    SimSignalIo,
    SimProgramRun,
    SimRawCommand,
    SimDevice,
):
    """Every mixin of this group in one device."""

    driver = "test.everything"
    Options = _Options


class _EverythingReversed(
    SimRawCommand,
    SimProgramRun,
    SimSignalIo,
    SimPowerSupply,
    SimGasFlowControl,
    SimPressureControl,
    SimDevice,
):
    """The same, with the mixins in the opposite order."""

    driver = "test.everything_reversed"
    Options = _Options


# -- fake real drivers, for generic twins to stand in for --------------------------


class _RealDriver(Device):
    """What the fake real drivers share.  There is nothing behind them: a twin only copies the interface."""

    async def stop(self) -> None:
        return None


class _Reactor(PressureControl, GasFlowControl, _RealDriver):
    """Fake real driver of a pressure reactor: a regulator that cannot ramp or vent, fed through a 500 sccm MFC."""

    driver = "acme.reactor"
    limits = {
        "set_pressure": {"pressure_mbar": {"min": 0, "max": 3000}, "reference": {"allowed": ["absolute"]}},
        "set_flow_rate": {"flow_rate_sccm": {"min": 0, "max": 500}},
    }
    unsupported_params = {"set_pressure": ["ramp_rate_mbar_s"]}

    async def pressure_mbar(self) -> float:
        return AMBIENT

    async def pressure_reference(self) -> Literal["absolute", "gauge"]:
        return "absolute"

    async def set_pressure(
        self,
        pressure_mbar: float,
        reference: Literal["absolute", "gauge"],
        ramp_rate_mbar_s: float | None = None,
    ) -> None:
        return None

    async def stop_pressure_control(self) -> None:
        return None

    async def target_pressure_mbar(self) -> float | None:
        return None

    async def set_flow_rate(self, flow_rate_sccm: float) -> None:
        return None

    async def stop_flow(self) -> None:
        return None

    async def flow_rate_sccm(self) -> float:
        return 0.0

    async def target_flow_rate_sccm(self) -> float | None:
        return None


class _Regulator(PressureControl, _RealDriver):
    """Fake real driver of a regulator that works in gauge pressure, from a rough vacuum to 8 bar."""

    driver = "acme.regulator"
    limits = {
        "set_pressure": {"pressure_mbar": {"min": -1013, "max": 8000}, "reference": {"allowed": ["gauge"]}}
    }

    async def pressure_mbar(self) -> float:
        return 0.0

    async def pressure_reference(self) -> Literal["absolute", "gauge"]:
        return "gauge"

    async def set_pressure(
        self,
        pressure_mbar: float,
        reference: Literal["absolute", "gauge"],
        ramp_rate_mbar_s: float | None = None,
    ) -> None:
        return None

    async def vent(self) -> None:
        return None

    async def stop_pressure_control(self) -> None:
        return None

    async def target_pressure_mbar(self) -> float | None:
        return None


class _RelaySupply(PowerSupply, SignalIo, _RealDriver):
    """Fake real driver of a bipolar 60 V / 10 A supply with a four-relay card."""

    driver = "acme.relay_supply"
    limits = {
        "set_output": {"voltage_v": {"min": -60, "max": 60}, "current_limit_a": {"max": 10}},
        "write_digital_output": {"channel": {"allowed": ["k1", "k2", "k3", "k4"]}},
    }

    async def set_output(self, voltage_v: float, current_limit_a: float) -> None:
        return None

    async def enable_output(self) -> None:
        return None

    async def disable_output(self) -> None:
        return None

    async def output_enabled(self) -> bool:
        return False

    async def output_voltage_v(self) -> float:
        return 0.0

    async def output_current_a(self) -> float:
        return 0.0

    async def target_voltage_v(self) -> float:
        return 0.0

    async def current_limit_a(self) -> float:
        return 0.0

    async def write_digital_output(self, channel: str, is_on: bool, pulse_s: float | None = None) -> None:
        return None

    async def set_outputs_safe(self) -> None:
        return None

    async def io_channels(self) -> list[IoChannel]:
        return []


class _Autosampler(ProgramRun, RawCommand, _RealDriver):
    """Fake real driver of an autosampler with two fixed methods and a raw command line."""

    driver = "acme.autosampler"
    limits = {"start_program": {"program_name": {"allowed": ["method_a", "method_b"]}}}

    async def start_program(
        self,
        program_name: str,
        parameters: dict[str, Any] | None = None,
        samples: list[Sample] | None = None,
        run_label: str | None = None,
    ) -> ProgramResult:
        return {}

    async def stop_program(self) -> None:
        return None

    async def programs(self) -> list[ProgramInfo]:
        return []

    async def active_program(self) -> str | None:
        return None

    async def send_raw_command(
        self, message: str, read_response: bool = True, timeout_s: float = 5.0
    ) -> RawResponse:
        return {"response": None}


class _Robot(ProgramRun, _RealDriver):
    """Fake real driver of a robot that runs stored protocols: it takes no sample lists and no run labels."""

    driver = "acme.robot"
    unsupported_params = {"start_program": ["samples", "run_label"]}

    async def start_program(
        self,
        program_name: str,
        parameters: dict[str, Any] | None = None,
        samples: list[Sample] | None = None,
        run_label: str | None = None,
    ) -> ProgramResult:
        return {}

    async def stop_program(self) -> None:
        return None

    async def programs(self) -> list[ProgramInfo]:
        return []

    async def active_program(self) -> str | None:
        return None


# -- helpers ---------------------------------------------------------------------

_D = TypeVar("_D", bound=SimDevice)


async def _make(
    cls: type[_D], manual: bool = True, device_id: str = "dev", **options: Any
) -> tuple[_D, _ManualClock]:
    """A connected device; with ``manual``, its models run on a manual clock (returned as well)."""
    device = cls(device_id, options={"time_scale": 10_000, "seed": 7, **options})
    clock = _ManualClock()
    if manual:
        device.clock = clock
        # Restart every model on the new clock, as SimDevice.setup does at construction.
        for klass in reversed(type(device).__mro__):
            init = vars(klass).get("sim_init")
            if init is not None:
                init(device)
    await device.connect()
    return device, clock


async def _ticks(count: int = 1) -> None:
    """Let other tasks take ``count`` steps; a command waiting on a manual clock sleeps once per step."""
    for _ in range(count):
        await asyncio.sleep(0)


async def _until(clock: _ManualClock, t: float) -> None:
    """Let waiting commands run until the manual clock has reached ``t``."""
    for _ in range(100_000):
        if clock.t >= t:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"nothing moved the clock to {t} s (it stands at {clock.t} s)")


async def _pressure(device: Any) -> float:
    """The true absolute pressure now: reading the gauge brings the model up to date."""
    await device.read("pressure_mbar")
    return float(device.sim_pressure_mbar)


async def _flow(device: Any) -> float:
    """The true flow now."""
    await device.read("flow_rate_sccm")
    return float(device.sim_flow_sccm)


async def _volts(device: Any) -> float:
    """The true terminal voltage now."""
    await device.read("output_voltage_v")
    return float(device.sim_output_v)


def _mode(device: Any) -> str:
    """What the pressure controller is doing ("hold", "control" or "vent"), looked up afresh."""
    return str(device.sim_pressure_mode)


def _sim_state(device: SimDevice) -> dict[str, Any]:
    """A copy of everything the mixins keep (their ``sim_`` attributes)."""
    return {name: copy.deepcopy(value) for name, value in vars(device).items() if name.startswith("sim_")}


@pytest.fixture(scope="module")
def twins() -> Registry:
    """A throw-away registry that knows this group's simulators, whatever else is installed."""
    registry = Registry(load_entry_points=False)
    for capability_id, mixin in _SIMULATORS.items():
        if not registry.has("simulators", capability_id):
            registry.register("simulators", capability_id, mixin)
    return registry


_PRESSURE_EXERCISE: dict[str, dict[str, Any]] = {
    "set_pressure": {"pressure_mbar": 500, "reference": "absolute", "ramp_rate_mbar_s": 50},
    "vent": {},
}
_FLOW_EXERCISE: dict[str, dict[str, Any]] = {"set_flow_rate": {"flow_rate_sccm": 200}}
_POWER_EXERCISE: dict[str, dict[str, Any]] = {
    "set_output": {"voltage_v": 5, "current_limit_a": 0.5},
    "enable_output": {},
}
_IO_EXERCISE: dict[str, dict[str, Any]] = {
    "read_analog_input": {"channel": "ai0"},
    "write_analog_output": {"channel": "ao0", "voltage_v": 1.5},
    "read_digital_input": {"channel": "di0"},
    "write_digital_output": {"channel": "do0", "is_on": True, "pulse_s": 1},
}
_PROGRAM_EXERCISE: dict[str, dict[str, Any]] = {
    "start_program": {"program_name": "prime", "run_label": "conformance"}
}
_RAW_EXERCISE: dict[str, dict[str, Any]] = {"send_raw_command": {"message": "*IDN?"}}


# -- interface and conformance ---------------------------------------------------


@pytest.mark.parametrize(
    ("device_cls", "capabilities"),
    [
        (_Gauge, [PressureSensing]),
        (_Controller, [PressureSensing, PressureControl]),
        (_Mfc, [GasFlowControl]),
        (_Psu, [PowerSupply]),
        (_Daq, [SignalIo]),
        (_Washer, [ProgramRun]),
        (_Scpi, [RawCommand]),
        (
            _Everything,
            [PressureSensing, PressureControl, GasFlowControl, PowerSupply, SignalIo, ProgramRun, RawCommand],
        ),
    ],
)
def test_every_member_is_implemented(device_cls: type[Device], capabilities: list[type]) -> None:
    interface = class_interface(device_cls)
    for capability in capabilities:
        spec = capability_spec(capability)
        assert spec.id in interface.capabilities
        # Optional members included: a twin must be able to stand in for any driver.
        assert set(spec.commands) <= set(interface.commands)
        assert set(spec.properties) <= set(interface.properties)


@pytest.mark.parametrize(
    ("device_cls", "options", "exercise"),
    [
        (_Gauge, {}, {}),
        (_Gauge, {"pressure_reference": "gauge"}, {}),
        (_Controller, {}, _PRESSURE_EXERCISE),
        (_Mfc, {}, _FLOW_EXERCISE),
        (_Psu, {}, _POWER_EXERCISE),
        (_Daq, {}, _IO_EXERCISE),
        (_Washer, {}, _PROGRAM_EXERCISE),
    ],
)
async def test_conformance(
    device_cls: type[Device], options: dict[str, Any], exercise: dict[str, dict[str, Any]]
) -> None:
    report = await check_driver(device_cls, options={"seed": 1, **options}, exercise=exercise)
    assert report.ok, report.summary()
    assert not report.not_exercised, report.summary()
    # Every long-running command could be started a second time and cancelled.
    assert not report.not_cancelled, report.summary()


async def test_conformance_raw_command_once_enabled() -> None:
    device = _Scpi("conformance", options={"time_scale": 1000, "seed": 1})
    assert "send_raw_command" not in device.commands  # opt-in: absent until the lab enables it
    device.enable_commands(["send_raw_command"])
    report = await check_driver(device, exercise=_RAW_EXERCISE)
    assert report.ok, report.summary()
    assert "send_raw_command" in report.exercised
    assert not report.not_exercised, report.summary()


@pytest.mark.parametrize("device_cls", [_Everything, _EverythingReversed])
async def test_conformance_of_every_mixin_in_one_device(device_cls: type[SimDevice]) -> None:
    device = device_cls("conformance", options={"time_scale": 1000, "seed": 1})
    device.enable_commands(["send_raw_command"])
    exercise = {
        **_PRESSURE_EXERCISE,
        **_FLOW_EXERCISE,
        **_POWER_EXERCISE,
        **_IO_EXERCISE,
        **_PROGRAM_EXERCISE,
        **_RAW_EXERCISE,
    }
    report = await check_driver(device, exercise=exercise)
    assert report.ok, report.summary()
    assert not report.not_exercised, report.summary()
    assert not report.not_cancelled, report.summary()


# -- composing the mixins --------------------------------------------------------


@pytest.mark.parametrize("device_cls", [_Everything, _EverythingReversed])
async def test_each_model_keeps_working_next_to_all_the_others(device_cls: type[SimDevice]) -> None:
    # The conformance kit cannot see a mixin whose helper another mixin has replaced (the
    # commands still run, the properties still read): only the physics shows it.
    device, clock = await _make(device_cls)
    await device.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    await device.invoke("set_flow_rate", {"flow_rate_sccm": 500})
    await device.invoke("set_output", {"voltage_v": 12, "current_limit_a": 1})
    await device.invoke("enable_output")
    await device.invoke("write_analog_output", {"channel": "ao0", "voltage_v": 2.5})
    await device.invoke("write_digital_output", {"channel": "do0", "is_on": True, "pulse_s": 60})
    run = asyncio.ensure_future(device.invoke("start_program", {"program_name": "prime"}))
    assert (await run)["elapsed_s"] == 30.0
    assert clock.t == pytest.approx(30.0)
    clock.advance(170)

    assert await _pressure(device) == pytest.approx(100 + (AMBIENT - 100) * math.exp(-200 / 15))
    assert await _flow(device) == pytest.approx(500.0)
    assert await _volts(device) == pytest.approx(12.0)
    assert await device.read("output_current_a") == pytest.approx(0.12, abs=0.002)
    assert await device.read("output_mode") == "cv"
    assert (await device.invoke("read_analog_input", {"channel": "ai0"}))["voltage_v"] == pytest.approx(
        2.5, abs=0.005
    )
    assert await device.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": False}  # pulse over

    # stop() is every mixin's safe state at once, and can be repeated.
    await device.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    for _ in range(2):
        await device.stop()
        assert await device.read("target_pressure_mbar") is None
        assert await device.read("target_flow_rate_sccm") is None
        assert await device.read("output_enabled") is False
        assert await device.read("active_program") is None
        state: Any = device
        assert state.sim_analog_outputs == {"ao0": 0.0}
        assert state.sim_digital_outputs == {"do0": False, "do1": False}
    assert await _pressure(device) < 101  # stopping does not vent


def test_helpers_carry_the_prefix_of_their_mixin() -> None:
    # In a composed device (an instrument, a generic twin) all mixins share one namespace: a
    # helper called "_advance" in two of them silently becomes one helper.
    hooks = {"sim_init", "sim_stop", "sim_precheck", "sim_connect"}
    seen: dict[str, type] = {}
    for mixin, (capability, prefix) in _MIXINS.items():
        spec = capability_spec(capability)
        members = set(spec.commands) | set(spec.properties)
        functions = {name for name, value in vars(mixin).items() if inspect.isfunction(value)}
        helpers = functions - members - hooks
        assert all(name.startswith(prefix) for name in helpers), (mixin.__name__, sorted(helpers))
        # What belongs to the device is left to the device.
        assert not {"setup", "stop", "precheck", "on_connect", "__init__", "Options"} & set(vars(mixin))
        for name in helpers:
            other = seen.setdefault(name, mixin)
            # Only a mixin that extends another (control extends sensing) may refine its helpers.
            assert other is mixin or issubclass(mixin, other), f"{name} is defined by two unrelated mixins"


def test_simulation_state_is_prefixed_documented_and_unique_to_its_mixin() -> None:
    everywhere = set(vars(_Bare("bare")))
    owners: dict[str, str] = {}
    for device_cls, mixins in (
        (_Gauge, [SimPressureSensing]),
        (_Controller, [SimPressureSensing, SimPressureControl]),
        (_Mfc, [SimGasFlowControl]),
        (_Psu, [SimPowerSupply]),
        (_Daq, [SimSignalIo]),
        (_Washer, [SimProgramRun]),
        (_Scpi, [SimRawCommand]),
    ):
        state = set(vars(device_cls("dev"))) - everywhere
        assert state, device_cls.__name__
        assert all(name.startswith("sim_") for name in state), sorted(state)
        documented = "".join(mixin.__doc__ or "" for mixin in mixins)
        assert "Simulation state:" in documented
        assert "Options:" in documented
        assert all(f"``{name}``" in documented for name in state), sorted(state)
        for name in state:
            owner = owners.setdefault(name, mixins[0].__name__)
            assert owner == mixins[0].__name__, f"{name} belongs to {owner} and to {mixins[0].__name__}"
    assert set(vars(_Everything("dev"))) - everywhere == set(owners)


def test_the_mixins_are_what_generic_twins_are_built_from() -> None:
    registry = Registry(load_entry_points=False)
    for capability_id, mixin in _SIMULATORS.items():
        assert registry.get("simulators", capability_id) is mixin


async def test_a_generic_twin_of_two_capabilities_simulates_both(twins: Registry) -> None:
    twin_cls, missing = build_twin(_Reactor, registry=twins)
    assert missing == []
    assert set(class_interface(twin_cls).capabilities) == {
        "gas_flow_control",
        "pressure_control",
        "pressure_sensing",
    }
    report = await check_driver(
        twin_cls,
        exercise={
            "set_pressure": {"pressure_mbar": 500, "reference": "absolute"},
            "set_flow_rate": {"flow_rate_sccm": 200},
        },
    )
    assert report.ok, report.summary()
    assert not report.not_exercised, report.summary()

    twin: Any
    twin, clock = await _make(twin_cls)
    # The twin offers what the driver offers: no vent valve, no ramp.
    assert set(twin.commands) == {"set_pressure", "stop_pressure_control", "set_flow_rate", "stop_flow"}
    assert "ramp_rate_mbar_s" not in twin.commands["set_pressure"].params["properties"]
    await twin.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    await twin.invoke("set_flow_rate", {"flow_rate_sccm": 300})
    clock.advance(200)
    assert await _pressure(twin) == pytest.approx(100 + (AMBIENT - 100) * math.exp(-200 / 15))
    assert await _flow(twin) == pytest.approx(300.0)
    await twin.stop()
    assert await twin.read("target_pressure_mbar") is None
    assert await twin.read("target_flow_rate_sccm") is None


async def test_a_twin_takes_its_scale_from_the_limits_of_its_driver(twins: Registry) -> None:
    # The twin of a 500 sccm controller is a 500 sccm controller: noise and valve leak are
    # fractions of that full scale, not of the 1000 sccm of the stand-alone simulator.
    twin: Any
    twin, clock = await _make(build_twin(_Reactor, registry=twins)[0])
    assert twin.sim_flow_sccm == pytest.approx(0.25)  # the closed valve passes 0.05 % of full scale
    await twin.invoke("set_flow_rate", {"flow_rate_sccm": 500})  # full scale is accepted ...
    with pytest.raises(InvalidParametersError):
        await twin.invoke("set_flow_rate", {"flow_rate_sccm": 501})  # ... and no more, as on the driver
    clock.advance(30)
    readings = [await twin.read("flow_rate_sccm") for _ in range(200)]
    assert statistics.fmean(readings) == pytest.approx(500, abs=0.2)
    assert 0.3 < statistics.stdev(readings) < 0.7  # 0.1 % of 500 sccm
    # The pump of a controller whose driver accepts 0 mbar gets (almost) there, and its gauge follows.
    await twin.invoke("set_pressure", {"pressure_mbar": 0, "reference": "absolute"})
    clock.advance(600)
    assert await _pressure(twin) == pytest.approx(0.001, rel=0.01)
    assert await twin.read("pressure_mbar") == pytest.approx(0.001, abs=0.5)


async def test_a_twin_has_the_ratings_and_the_lines_of_its_driver(twins: Registry) -> None:
    twin_cls, missing = build_twin(_RelaySupply, registry=twins)
    assert missing == []
    report = await check_driver(
        twin_cls,
        exercise={
            "set_output": {"voltage_v": 48, "current_limit_a": 8},
            "enable_output": {},
            "write_digital_output": {"channel": "k3", "is_on": True, "pulse_s": 1},
        },
    )
    assert report.ok, report.summary()
    assert not report.not_exercised, report.summary()

    twin: Any
    twin, clock = await _make(twin_cls)
    assert set(twin.commands) == {
        "set_output",
        "enable_output",
        "disable_output",
        "write_digital_output",
        "set_outputs_safe",
    }
    # What the driver's interface accepts, its twin does not refuse: 48 V on a 60 V supply ...
    await twin.invoke("set_output", {"voltage_v": 48, "current_limit_a": 8})
    await twin.precheck("set_output", {"voltage_v": 48, "current_limit_a": 8})
    # ... and the other polarity of a bipolar one.
    await twin.invoke("set_output", {"voltage_v": -12, "current_limit_a": 1})
    with pytest.raises(InvalidParametersError):
        await twin.invoke("set_output", {"voltage_v": 61, "current_limit_a": 1})
    await twin.invoke("enable_output")
    clock.advance(1)
    assert await _volts(twin) == pytest.approx(-12.0)
    assert await twin.read("output_current_a") == pytest.approx(-0.12, abs=0.002)

    # Its lines are the driver's four relays, under their own names.
    assert await twin.read("io_channels") == [
        {"channel": name, "signal": "digital", "direction": "output", "label": None}
        for name in ("k1", "k2", "k3", "k4")
    ]
    await twin.invoke("write_digital_output", {"channel": "k2", "is_on": True})
    assert twin.sim_digital_outputs == {"k1": False, "k2": True, "k3": False, "k4": False}
    assert twin.sim_analog_outputs == {}
    with pytest.raises(InvalidParametersError):
        await twin.invoke("write_digital_output", {"channel": "do0", "is_on": True})
    await twin.stop()
    assert twin.sim_digital_outputs == {"k1": False, "k2": False, "k3": False, "k4": False}
    assert twin.sim_output_on is False


async def test_a_twin_works_in_the_reference_its_driver_pins(twins: Registry) -> None:
    twin_cls, missing = build_twin(_Regulator, registry=twins)
    assert missing == []
    report = await check_driver(
        twin_cls, exercise={"set_pressure": {"pressure_mbar": 500, "reference": "gauge"}, "vent": {}}
    )
    assert report.ok, report.summary()

    twin: Any
    twin, clock = await _make(twin_cls)
    assert twin.commands["set_pressure"].params["properties"]["reference"]["enum"] == ["gauge"]
    assert await twin.read("pressure_reference") == "gauge"
    assert await twin.read("pressure_mbar") == pytest.approx(0, abs=1)
    # The highest setpoint the driver accepts is reached, and the gauge can read it.
    await twin.invoke("set_pressure", {"pressure_mbar": 8000, "reference": "gauge"})
    clock.advance(600)
    assert await _pressure(twin) == pytest.approx(8000 + AMBIENT)
    assert await twin.read("pressure_mbar") == pytest.approx(8000, abs=10)
    # So is the lowest one, a rough vacuum of 0.25 mbar absolute.
    await twin.invoke("set_pressure", {"pressure_mbar": -1013, "reference": "gauge"})
    clock.advance(600)
    assert await _pressure(twin) == pytest.approx(0.25)
    assert await twin.read("pressure_mbar") == pytest.approx(-1013, abs=1)


async def test_a_twin_runs_the_programs_its_driver_pins(twins: Registry) -> None:
    twin_cls, missing = build_twin(_Autosampler, registry=twins)
    assert missing == []
    report = await check_driver(twin_cls, exercise={"start_program": {"program_name": "method_a"}})
    assert report.ok, report.summary()
    assert not report.not_exercised, report.summary()
    assert not report.not_cancelled, report.summary()

    twin: Any
    twin, clock = await _make(twin_cls)
    assert set(twin.commands) == {"start_program", "stop_program"}  # the raw line stays opt-in
    assert set(twin.properties) == {"programs", "active_program"}  # as on the driver: no remaining time
    # The names the driver's interface accepts are programs of the twin: stand-ins, and said to be.
    listed = await twin.read("programs")
    assert [program["program_name"] for program in listed] == ["method_a", "method_b"]
    assert all("Stand-in" in program["description"] for program in listed)
    with pytest.raises(InvalidParametersError):
        await twin.invoke("start_program", {"program_name": "prime"})  # not on the driver, so not here
    # Nothing is known about their settings, so nothing about them is refused.
    request = {
        "program_name": "method_b",
        "parameters": {"injection_depth_mm": 2.5},
        "samples": [{"sample_id": "S-1"}, {"sample_id": "S-2"}],
    }
    await twin.precheck("start_program", request)
    result = await twin.invoke("start_program", request)
    assert result["elapsed_s"] == 120.0
    assert clock.t == pytest.approx(120.0)
    assert result["artifact_uris"] == ["sim://dev/runs/run-0001/S-1.csv", "sim://dev/runs/run-0001/S-2.csv"]
    assert (await twin.invoke("start_program", {"program_name": "method_a"}))["elapsed_s"] == 60.0
    twin.enable_commands(["send_raw_command"])
    assert (await twin.invoke("send_raw_command", {"message": "*IDN?"}))["response"].startswith("labmux,")


async def test_a_twin_lists_no_program_that_its_interface_cannot_start(twins: Registry) -> None:
    twin_cls, missing = build_twin(_Robot, registry=twins)
    assert missing == []
    report = await check_driver(twin_cls, exercise={"start_program": {"program_name": "prime"}})
    assert report.ok, report.summary()
    assert not report.not_exercised, report.summary()

    twin: Any
    twin, clock = await _make(twin_cls)
    assert set(twin.commands["start_program"].params["properties"]) == {"program_name", "parameters"}
    # The gradient cannot be started without a sample list, and this interface has none to give:
    # listing it would offer a program whose every start ends in "give samples".
    listed = [program["program_name"] for program in await twin.read("programs")]
    assert listed == ["prime", "wash_96_3x"]
    for name in listed:
        await twin.precheck("start_program", {"program_name": name})
        assert (await twin.invoke("start_program", {"program_name": name}))["artifact_uris"]
    assert clock.t == pytest.approx(150.0)
    with pytest.raises(InvalidParametersError, match="no program") as caught:
        await twin.invoke("start_program", {"program_name": "hplc_gradient_10min"})
    assert caught.value.hint and "samples" not in caught.value.hint
    # Where sample lists can be given, the gradient is there (see the tests of the programs below).
    washer, _ = await _make(_Washer)
    assert len(await washer.read("programs")) == 3


# -- interlocks, as the lab sees them --------------------------------------------


async def test_prechecks_refuse_without_changing_anything() -> None:
    device, clock = await _make(_Everything)
    await device.invoke("set_pressure", {"pressure_mbar": 300, "reference": "absolute"})
    clock.advance(60)
    venting = asyncio.ensure_future(device.invoke("vent"))
    running = asyncio.ensure_future(device.invoke("start_program", {"program_name": "wash_96_3x"}))
    await _ticks(3)
    before = _sim_state(device)
    noise = device.rng.getstate()
    refused: list[tuple[str, dict[str, Any], type[LabmuxError]]] = [
        ("set_pressure", {"pressure_mbar": 100, "reference": "absolute"}, InterlockError),  # venting
        ("set_pressure", {"pressure_mbar": 100, "reference": "gauge"}, InvalidParametersError),
        ("set_pressure", {"pressure_mbar": -1, "reference": "absolute"}, InvalidParametersError),
        ("set_flow_rate", {"flow_rate_sccm": 2000}, InvalidParametersError),
        ("set_output", {"voltage_v": 31, "current_limit_a": 1}, InvalidParametersError),
        ("set_output", {"voltage_v": 5, "current_limit_a": 6}, InvalidParametersError),
        ("enable_output", {}, InterlockError),  # no setpoints given yet
        ("start_program", {"program_name": "prime"}, DeviceBusyError),  # one is running
        ("start_program", {"program_name": "no_such_program"}, InvalidParametersError),
        ("write_digital_output", {"channel": "ai0", "is_on": True}, InvalidParametersError),
        ("write_analog_output", {"channel": "ao0", "voltage_v": 11}, InvalidParametersError),
        ("read_analog_input", {"channel": "do1"}, InvalidParametersError),
        ("read_digital_input", {"channel": "nowhere"}, InvalidParametersError),
    ]
    for command, params, error in refused:
        with pytest.raises(error) as caught:
            await device.precheck(command, params)
        assert caught.value.hint, command  # every refusal says what to do instead
    accepted: list[tuple[str, dict[str, Any]]] = [
        ("set_flow_rate", {"flow_rate_sccm": 1000}),
        ("set_output", {"voltage_v": 30, "current_limit_a": 5}),
        ("write_analog_output", {"channel": "ao0", "voltage_v": -10}),
        ("write_digital_output", {"channel": "do1", "is_on": True, "pulse_s": 5}),
        ("read_digital_input", {"channel": "di1"}),
        ("send_raw_command", {"message": "*RST"}),
        ("vent", {}),
    ]
    for command, params in accepted:
        await device.precheck(command, params)
    # A precheck only looks: neither the models nor the noise generator have moved.
    assert _sim_state(device) == before
    assert device.rng.getstate() == noise
    await device.stop()
    with pytest.raises(CommandStoppedError, match="was stopped after"):
        await running
    await venting


async def test_a_lab_refuses_what_an_interlock_forbids_before_anyone_is_asked() -> None:
    psu, _ = await _make(_Psu)
    approver = Approver(True)
    ctx = CallContext(actor="pat", source="test", approver=approver)
    lab = Lab("bench")
    lab.add_device(psu)
    async with lab:
        with pytest.raises(InterlockError, match="setpoints"):
            await lab.submit("dev", "enable_output", ctx=ctx)
        assert approver.requests == []  # refused at the door: there was nothing to approve
        job = await lab.execute("dev", "set_output", {"voltage_v": 12, "current_limit_a": 1}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        job = await lab.execute("dev", "enable_output", ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert psu.sim_output_on is True
        assert [request.title for request in approver.requests] == ["dev.set_output", "dev.enable_output"]


async def test_long_running_commands_report_their_progress_to_the_lab() -> None:
    washer, washer_clock = await _make(_Washer, device_id="washer")
    ctl, ctl_clock = await _make(_Controller, device_id="ctl")
    await ctl.invoke("set_pressure", {"pressure_mbar": 20, "reference": "absolute"})
    ctl_clock.advance(300)
    progress: dict[str, list[float]] = {}

    def listen(event: Event) -> None:
        if event.type == "job.progress":
            progress.setdefault(event.data["job_id"], []).append(event.data["progress"])

    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("bench")
    lab.add_device(washer)
    lab.add_device(ctl)
    lab.events.add_listener(listen)
    async with lab:
        run = await lab.execute("washer", "start_program", {"program_name": "prime"}, ctx=ctx)
        vent = await lab.execute("ctl", "vent", ctx=ctx)
        sequence = await lab.execute(
            "washer",
            "start_program",
            {
                "program_name": "hplc_gradient_10min",
                "samples": [{"sample_id": f"S-{n}", "position": f"A{n}"} for n in range(1, 5)],
            },
            ctx=ctx,
        )
    assert run.state is JobState.SUCCEEDED
    assert run.result == {
        "run_id": "run-0001",
        "elapsed_s": 30.0,
        "artifact_uris": ["sim://washer/runs/run-0001/data.csv"],
    }
    assert vent.state is JobState.SUCCEEDED
    assert sequence.state is JobState.SUCCEEDED
    assert washer_clock.t == pytest.approx(30.0 + 2400.0)
    for job in (run, vent, sequence):
        steps = progress[job.id]
        assert len(steps) >= 10
        assert steps == sorted(steps)
        assert 0 < steps[0] < 0.2
        assert steps[-1] == 1.0
    assert len(progress[run.id]) == 30  # one look a second, each passed on ...
    assert 190 <= len(progress[sequence.id]) <= 201  # ... but 40 minutes are not 2400 messages
    assert abs(ctl.sim_pressure_mbar - AMBIENT) <= 1.0


# -- determinism -----------------------------------------------------------------


async def _story(seed: int, looks: int = 1) -> tuple[list[float], list[float]]:
    """A composed device through a fixed sequence of events: its readings, and its true state after each step.

    With ``looks`` > 1 every step is taken in that many smaller ones, with every reading taken
    twice at each of them.
    """
    device, clock = await _make(_Everything, seed=seed)
    state: Any = device
    await device.invoke(
        "set_pressure", {"pressure_mbar": 200, "reference": "absolute", "ramp_rate_mbar_s": 20}
    )
    await device.invoke("set_flow_rate", {"flow_rate_sccm": 250})
    await device.invoke("set_output", {"voltage_v": 12, "current_limit_a": 1})
    await device.invoke("enable_output")
    await device.invoke("write_analog_output", {"channel": "ao0", "voltage_v": 2.5})
    readings: list[float] = []
    truth: list[float] = []
    # Short steps while the output stage slews and the flow rises, long ones for the pressure.
    for step, seconds in enumerate([0.01, 0.01, 0.01, 0.3, 0.3, 7.0, 7.0, 0.5, 0.5, 30.0, 30.0]):
        for _ in range(looks):
            clock.advance(seconds / looks)
            for _ in range(1 if looks == 1 else 2):
                readings.append(await device.read("pressure_mbar"))
                readings.append(await device.read("flow_rate_sccm"))
                readings.append(await device.read("output_voltage_v"))
                readings.append(await device.read("output_current_a"))
                readings.append((await device.invoke("read_analog_input", {"channel": "ai0"}))["voltage_v"])
        truth += [state.sim_pressure_mbar, state.sim_flow_sccm, state.sim_output_v]
        if step == 6:
            await device.invoke("disable_output")
            await device.invoke("stop_flow")
            await device.invoke("stop_pressure_control")
        if step == 8:
            await device.invoke("vent")
    return readings, truth


async def test_readings_are_reproducible_under_a_seed_and_noise_never_reaches_the_model() -> None:
    first, truth = await _story(seed=11)
    again, _ = await _story(seed=11)
    other, other_truth = await _story(seed=12)
    assert first == again
    assert first != other
    # Every reading carries its own noise (only the current of a switched-off output is exactly 0).
    noisy = [reading for reading in first if reading != 0]
    assert len(set(noisy)) == len(noisy) > 40
    # The seed changes the noise on the readings and nothing about what the hardware did.
    assert other_truth == truth


async def test_looking_more_often_does_not_change_what_happens() -> None:
    # Bringing a model up to date in many small steps must end where one large step ends, and
    # reading a property twice must not move it twice: a model that integrated per look, or
    # counted the time since the last command at every look, would drift away from itself here.
    _, once = await _story(seed=11)
    _, often = await _story(seed=11, looks=25)
    assert len(once) == len(often) == 33
    assert often == pytest.approx(once, rel=1e-9, abs=1e-9)
    assert len({round(value, 6) for value in once}) > 25  # the story does move all three models


# -- pressure --------------------------------------------------------------------


async def test_gauge_reads_ambient_in_its_reference() -> None:
    absolute, _ = await _make(_Gauge)
    relative, _ = await _make(_Gauge, pressure_reference="gauge")
    assert await absolute.read("pressure_reference") == "absolute"
    assert await relative.read("pressure_reference") == "gauge"
    assert await absolute.read("pressure_mbar") == pytest.approx(AMBIENT, abs=1)
    assert await relative.read("pressure_mbar") == pytest.approx(0, abs=1)
    high, _ = await _make(_Gauge, ambient_mbar=850.0)  # a lab in the mountains
    assert await high.read("pressure_mbar") == pytest.approx(850, abs=1)


def test_an_unknown_pressure_reference_is_refused_when_the_device_is_created() -> None:
    with pytest.raises(ConfigurationError, match="pressure_reference") as caught:
        _Gauge("dev", options={"pressure_reference": "relative"})
    assert caught.value.hint


async def test_gauge_out_of_range_is_an_error_not_a_clipped_number() -> None:
    gauge, _ = await _make(_Gauge)
    gauge.sim_pressure_mbar = 9000.0
    with pytest.raises(DeviceError, match="overrange") as caught:
        await gauge.read("pressure_mbar")
    assert caught.value.device_code == "overrange"
    assert caught.value.hint
    gauge.sim_pressure_mbar = 0.01
    with pytest.raises(DeviceError, match="underrange") as caught:
        await gauge.read("pressure_mbar")
    assert caught.value.device_code == "underrange"
    small, _ = await _make(_Gauge, sensor_min_mbar=900.0, sensor_max_mbar=1100.0)
    assert await small.read("pressure_mbar") == pytest.approx(AMBIENT, abs=1)
    small.sim_pressure_mbar = 899.0
    with pytest.raises(DeviceError, match="underrange"):
        await small.read("pressure_mbar")


async def test_gauge_noise_is_the_resolution_of_a_gauge() -> None:
    gauge, _ = await _make(_Gauge)
    readings = [await gauge.read("pressure_mbar") for _ in range(300)]
    assert statistics.fmean(readings) == pytest.approx(AMBIENT, abs=0.05)
    # 0.02 mbar + 0.01 % of the reading: about 0.12 mbar at ambient, not a whole millibar.
    assert 0.08 < statistics.stdev(readings) < 0.17
    assert gauge.sim_pressure_mbar == AMBIENT  # reading does not disturb the volume


async def test_pump_down_approaches_the_setpoint_over_time() -> None:
    ctl, clock = await _make(_Controller)
    assert await ctl.read("target_pressure_mbar") is None
    await ctl.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    # Returns once accepted: the setpoint is active, the pressure has not moved yet.
    assert clock.t == 0.0
    assert await ctl.read("target_pressure_mbar") == 100
    assert await _pressure(ctl) == AMBIENT
    clock.advance(15)  # one time constant
    assert await _pressure(ctl) == pytest.approx(100 + (AMBIENT - 100) * math.exp(-1))
    clock.advance(150)
    assert await _pressure(ctl) == pytest.approx(100 + (AMBIENT - 100) * math.exp(-11))
    assert await ctl.read("pressure_mbar") == pytest.approx(100, abs=0.5)
    # A new setpoint replaces the old one and is approached from where the pressure is.
    await ctl.invoke("set_pressure", {"pressure_mbar": 600, "reference": "absolute"})
    start = await _pressure(ctl)
    clock.advance(30)
    assert await _pressure(ctl) == pytest.approx(600 + (start - 600) * math.exp(-2))


async def test_a_ramp_holds_the_rate_and_eases_into_the_target() -> None:
    ctl, clock = await _make(_Controller)
    target = AMBIENT - 200
    await ctl.invoke(
        "set_pressure", {"pressure_mbar": target, "reference": "absolute", "ramp_rate_mbar_s": 2}
    )
    assert ctl.sim_pressure_ramp_mbar_s == 2.0
    clock.advance(50)
    assert await _pressure(ctl) == pytest.approx(AMBIENT - 100)  # 2 mbar/s for 50 s
    clock.advance(35)
    # 30 mbar before the target the lag alone is as slow as the ramp (rate x time constant) ...
    assert await _pressure(ctl) == pytest.approx(target + 30)
    clock.advance(15)
    # ... and takes over: the pressure eases in instead of overshooting.
    assert await _pressure(ctl) == pytest.approx(target + 30 * math.exp(-1))
    clock.advance(300)
    assert await _pressure(ctl) == pytest.approx(target, abs=1e-6)
    await ctl.invoke("stop_pressure_control")
    assert ctl.sim_pressure_ramp_mbar_s is None


@pytest.mark.parametrize("ramp", [2.0, 40.0, 1000.0, 100_000.0])
async def test_a_ramp_never_makes_the_hardware_faster_than_it_is(ramp: float) -> None:
    ramped, ramped_clock = await _make(_Controller)
    plain, plain_clock = await _make(_Controller)
    await ramped.invoke(
        "set_pressure", {"pressure_mbar": 100, "reference": "absolute", "ramp_rate_mbar_s": ramp}
    )
    await plain.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    previous = AMBIENT
    for _ in range(120):
        ramped_clock.advance(1)
        plain_clock.advance(1)
        with_ramp, without = await _pressure(ramped), await _pressure(plain)
        assert with_ramp >= without - 1e-9  # pumping down: never ahead of the unramped pump
        assert previous - with_ramp <= ramp * 1 + 1e-9  # and never faster than the ramp
        previous = with_ramp
    if ramp >= 1000:  # faster than the pump can go: the ramp changes nothing
        assert await _pressure(ramped) == pytest.approx(await _pressure(plain))


async def test_a_ramp_rate_of_zero_never_reaches_the_model_and_would_hold_the_pressure() -> None:
    ctl, clock = await _make(_Controller)
    with pytest.raises(InvalidParametersError):
        await ctl.invoke(
            "set_pressure", {"pressure_mbar": 100, "reference": "absolute", "ramp_rate_mbar_s": 0}
        )
    assert _mode(ctl) == "hold"
    # Past the schema (a direct call, injected state) the model stays total: a rate of nothing is a
    # pressure that does not move, not a ZeroDivisionError when it is next read.
    await ctl.set_pressure(100, "absolute", 0.0)
    clock.advance(60)
    assert await _pressure(ctl) == AMBIENT
    assert await ctl.read("pressure_mbar") == pytest.approx(AMBIENT, abs=1)
    ctl.sim_pressure_ramp_mbar_s = -5.0
    clock.advance(60)
    assert await _pressure(ctl) == AMBIENT
    ctl.sim_pressure_ramp_mbar_s = 4.0  # ... and moves on from there once it may
    clock.advance(10)
    assert await _pressure(ctl) == pytest.approx(AMBIENT - 40)


async def test_an_unreachable_setpoint_is_approached_as_far_as_the_hardware_goes() -> None:
    ctl, clock = await _make(_Controller)
    await ctl.invoke("set_pressure", {"pressure_mbar": 0.5, "reference": "absolute"})
    clock.advance(600)
    assert await _pressure(ctl) == pytest.approx(2.0)  # the pump's ultimate pressure
    assert await ctl.read("pressure_mbar") == pytest.approx(2.0, abs=0.3)
    assert await ctl.read("target_pressure_mbar") == 0.5  # the setpoint is still what was asked for
    await ctl.invoke("set_pressure", {"pressure_mbar": 9000, "reference": "absolute"})
    clock.advance(600)
    assert await _pressure(ctl) == pytest.approx(6000.0)  # the supply pressure
    assert await ctl.read("pressure_mbar") == pytest.approx(6000, abs=10)
    # A better pump is a matter of options, and the gauge is chosen to match it.
    turbo, turbo_clock = await _make(_Controller, ultimate_pressure_mbar=0.01)
    await turbo.invoke("set_pressure", {"pressure_mbar": 0, "reference": "absolute"})
    turbo_clock.advance(600)
    assert await _pressure(turbo) == pytest.approx(0.01)


async def test_a_setpoint_in_the_other_reference_is_refused_not_converted() -> None:
    ctl, _ = await _make(_Controller)
    with pytest.raises(InvalidParametersError, match="refused, not converted") as caught:
        await ctl.invoke("set_pressure", {"pressure_mbar": 200, "reference": "gauge"})
    assert caught.value.hint and "absolute" in caught.value.hint
    with pytest.raises(InvalidParametersError, match="perfect vacuum"):
        await ctl.invoke("set_pressure", {"pressure_mbar": -5, "reference": "absolute"})
    assert await ctl.read("target_pressure_mbar") is None
    assert _mode(ctl) == "hold"


async def test_a_gauge_reference_controller_takes_negative_setpoints_for_vacuum() -> None:
    reg, clock = await _make(_Controller, pressure_reference="gauge")
    assert await reg.read("pressure_reference") == "gauge"
    await reg.invoke("set_pressure", {"pressure_mbar": -500, "reference": "gauge"})
    assert await reg.read("target_pressure_mbar") == -500
    clock.advance(300)
    assert await _pressure(reg) == pytest.approx(AMBIENT - 500)
    assert await reg.read("pressure_mbar") == pytest.approx(-500, abs=1)
    with pytest.raises(InvalidParametersError, match="refused, not converted"):
        await reg.invoke("set_pressure", {"pressure_mbar": 200, "reference": "absolute"})
    with pytest.raises(InvalidParametersError, match="perfect vacuum"):
        await reg.invoke("set_pressure", {"pressure_mbar": -1050, "reference": "gauge"})
    # A setpoint reads back as it was given, although the model keeps it in absolute mbar.
    for setpoint in (-333.3, -0.1, 150.7, 1e-6):
        await reg.invoke("set_pressure", {"pressure_mbar": setpoint, "reference": "gauge"})
        assert await reg.read("target_pressure_mbar") == setpoint


async def test_stop_pressure_control_keeps_the_vacuum() -> None:
    ctl, clock = await _make(_Controller)
    await ctl.invoke("set_pressure", {"pressure_mbar": 50, "reference": "absolute"})
    clock.advance(300)
    reached = await _pressure(ctl)
    assert reached == pytest.approx(50, abs=0.001)
    await ctl.invoke("stop_pressure_control")
    await ctl.invoke("stop_pressure_control")  # idempotent
    assert await ctl.read("target_pressure_mbar") is None
    assert _mode(ctl) == "hold"
    clock.advance(30)
    # Nothing is vented: the volume only leaks towards ambient, over half an hour.
    leaked = AMBIENT + (reached - AMBIENT) * math.exp(-30 / 1800)
    assert await _pressure(ctl) == pytest.approx(leaked)
    assert leaked < 70
    await ctl.stop()
    await ctl.stop()
    assert await _pressure(ctl) == pytest.approx(leaked)
    clock.advance(36_000)
    assert await _pressure(ctl) == pytest.approx(AMBIENT, abs=0.01)  # ten hours later it has leaked away


async def test_vent_returns_at_ambient_and_refuses_setpoints_meanwhile() -> None:
    ctl, clock = await _make(_Controller)
    await ctl.invoke("set_pressure", {"pressure_mbar": 20, "reference": "absolute"})
    clock.advance(300)
    evacuated = await _pressure(ctl)
    started = clock.t
    venting = asyncio.ensure_future(ctl.invoke("vent"))
    await _ticks()
    assert not venting.done()  # a vent takes time
    assert clock.t == started + 1.0  # the command waits on the simulated clock, a second at a time
    assert await ctl.read("target_pressure_mbar") is None  # control has ended
    assert _mode(ctl) == "vent"
    assert evacuated < await _pressure(ctl) < AMBIENT - 100
    with pytest.raises(InterlockError, match="vented"):
        await ctl.precheck("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    with pytest.raises(InterlockError, match="vented") as caught:
        await ctl.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    assert caught.value.hint and "vent" in caught.value.hint
    assert _mode(ctl) == "vent"  # the refused setpoint changed nothing
    await venting
    # The command returned when the pressure was within 1 mbar of ambient, and not before.
    duration = 4.0 * math.log(AMBIENT - evacuated)
    assert clock.t - started == pytest.approx(duration)
    assert ctl.sim_pressure_mbar == pytest.approx(AMBIENT - 1.0)
    assert _mode(ctl) == "hold"  # the vent valve has closed again
    # Once vented, new setpoints are accepted again.
    await ctl.precheck("set_pressure", {"pressure_mbar": 500, "reference": "absolute"})
    await ctl.invoke("set_pressure", {"pressure_mbar": 500, "reference": "absolute"})
    assert await ctl.read("target_pressure_mbar") == 500


async def test_vent_cannot_be_cut_short_by_cancelling_or_stopping() -> None:
    ctl, clock = await _make(_Controller)
    await ctl.invoke("set_pressure", {"pressure_mbar": 20, "reference": "absolute"})
    clock.advance(300)
    venting = asyncio.ensure_future(ctl.invoke("vent"))
    await _ticks(2)
    venting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await venting
    await ctl.stop()
    await ctl.stop()
    # The valve is open and stays open: the volume is on its way to ambient, whoever waits for it.
    assert _mode(ctl) == "vent"
    with pytest.raises(InterlockError, match="vented"):
        await ctl.precheck("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    clock.advance(ctl.sim_vent_until - clock.t)
    await ctl.precheck("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})  # the vent is over
    assert await _pressure(ctl) == pytest.approx(AMBIENT - 1.0)
    assert _mode(ctl) == "hold"


async def test_a_second_vent_waits_for_the_one_under_way() -> None:
    ctl, clock = await _make(_Controller)
    await ctl.invoke("set_pressure", {"pressure_mbar": 20, "reference": "absolute"})
    clock.advance(300)
    first = asyncio.ensure_future(ctl.invoke("vent"))
    await _ticks(3)
    end = ctl.sim_vent_until
    second = asyncio.ensure_future(ctl.invoke("vent"))
    await asyncio.gather(first, second)
    assert ctl.sim_vent_until == end  # not started over
    assert clock.t == pytest.approx(end)
    # Venting a volume that is at ambient already takes no time.
    before = clock.t
    await ctl.invoke("vent")
    assert clock.t == before


async def test_time_constants_of_zero_make_the_hardware_instant() -> None:
    ctl, clock = await _make(
        _Controller, pressure_time_constant_s=0.0, vent_time_constant_s=0.0, leak_time_constant_s=0.0
    )
    await ctl.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    clock.advance(0.001)
    assert await _pressure(ctl) == 100.0
    await ctl.invoke("set_pressure", {"pressure_mbar": 300, "reference": "absolute", "ramp_rate_mbar_s": 10})
    clock.advance(5)
    assert await _pressure(ctl) == pytest.approx(150.0)  # the ramp still holds
    before = clock.t
    await ctl.invoke("vent")
    assert clock.t == before
    assert await _pressure(ctl) == AMBIENT
    mfc, mfc_clock = await _make(_Mfc, flow_time_constant_s=0.0)
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 400})
    mfc_clock.advance(0.001)
    assert await _flow(mfc) == 400.0
    psu, psu_clock = await _make(_Psu, slew_time_constant_s=0.0, discharge_time_constant_s=0.0)
    await psu.invoke("set_output", {"voltage_v": 12, "current_limit_a": 1})
    await psu.invoke("enable_output")
    psu_clock.advance(0.001)
    assert await _volts(psu) == 12.0
    await psu.invoke("disable_output")
    psu_clock.advance(0.001)
    assert await _volts(psu) == 0.0


# -- gas flow --------------------------------------------------------------------


async def test_flow_settles_to_the_setpoint_within_seconds() -> None:
    mfc, clock = await _make(_Mfc)
    assert await mfc.read("target_flow_rate_sccm") is None
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 500})
    assert clock.t == 0.0  # accepted at once ...
    assert await mfc.read("target_flow_rate_sccm") == 500
    assert await _flow(mfc) == pytest.approx(0.5)  # ... and not yet followed
    clock.advance(0.7)  # one time constant
    assert await _flow(mfc) == pytest.approx(500 - 499.5 * math.exp(-1))
    clock.advance(4.3)
    assert await _flow(mfc) == pytest.approx(500, abs=0.5)
    assert await mfc.read("flow_rate_sccm") == pytest.approx(500, abs=10)
    assert await mfc.read("gas_type") == "N2"
    argon, _ = await _make(_Mfc, gas_type="Ar")
    assert await argon.read("gas_type") == "Ar"


async def test_flow_does_not_follow_when_the_supply_is_empty() -> None:
    mfc, clock = await _make(_Mfc)
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 400})
    clock.advance(10)
    assert await _flow(mfc) == pytest.approx(400, abs=0.01)
    mfc.sim_supply_ok = False  # the cylinder runs empty now
    clock.advance(10)
    assert await _flow(mfc) == pytest.approx(0, abs=0.01)
    assert await mfc.read("flow_rate_sccm") == pytest.approx(0, abs=10)
    assert await mfc.read("target_flow_rate_sccm") == 400  # the setpoint is still active
    mfc.sim_supply_ok = True  # a new cylinder
    clock.advance(10)
    assert await _flow(mfc) == pytest.approx(400, abs=0.01)


async def test_stop_flow_closes_the_valve_and_is_idempotent() -> None:
    mfc, clock = await _make(_Mfc)
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 800})
    clock.advance(10)
    await mfc.invoke("stop_flow")
    await mfc.invoke("stop_flow")
    assert await mfc.read("target_flow_rate_sccm") is None
    assert await _flow(mfc) == pytest.approx(800, abs=0.01)  # a valve does not close in no time
    clock.advance(10)
    assert await _flow(mfc) == pytest.approx(0.5, abs=0.001)  # no tight shut-off: a trace still passes
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 300})
    await mfc.stop()
    await mfc.stop()
    assert await mfc.read("target_flow_rate_sccm") is None
    clock.advance(10)
    assert await _flow(mfc) == pytest.approx(0.5, abs=0.001)


async def test_a_setpoint_of_zero_stays_active_and_closes_the_valve_like_stop_flow() -> None:
    mfc, clock = await _make(_Mfc)
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 600})
    clock.advance(10)
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 0})
    assert await mfc.read("target_flow_rate_sccm") == 0  # active, not "control is off"
    clock.advance(10)
    # The same closed valve as after stop_flow, so the same trace of gas.
    assert await _flow(mfc) == pytest.approx(0.5, abs=0.001)
    tight, tight_clock = await _make(_Mfc, valve_leak_sccm=0.0)
    await tight.invoke("set_flow_rate", {"flow_rate_sccm": 0})
    tight_clock.advance(10)
    assert await _flow(tight) == 0.0


async def test_flow_above_full_scale_is_refused() -> None:
    mfc, _ = await _make(_Mfc)
    with pytest.raises(InvalidParametersError, match="full scale") as caught:
        await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 5000})
    assert caught.value.hint and "1000" in caught.value.hint
    with pytest.raises(InvalidParametersError, match="full scale"):
        await mfc.precheck("set_flow_rate", {"flow_rate_sccm": 1000.5})
    with pytest.raises(InvalidParametersError):
        await mfc.invoke("set_flow_rate", {"flow_rate_sccm": -1})
    assert await mfc.read("target_flow_rate_sccm") is None
    await mfc.invoke("set_flow_rate", {"flow_rate_sccm": 1000})  # full scale itself can be metered


async def test_noise_and_leak_scale_with_the_full_scale_of_the_controller() -> None:
    small, clock = await _make(_Mfc, full_scale_sccm=10.0)
    assert await _flow(small) == pytest.approx(0.005)
    with pytest.raises(InvalidParametersError, match="full scale"):
        await small.invoke("set_flow_rate", {"flow_rate_sccm": 11})
    await small.invoke("set_flow_rate", {"flow_rate_sccm": 5})
    clock.advance(30)
    readings = [await small.read("flow_rate_sccm") for _ in range(200)]
    assert statistics.fmean(readings) == pytest.approx(5, abs=0.005)
    assert 0.007 < statistics.stdev(readings) < 0.013  # 0.1 % of 10 sccm


# -- power supply ----------------------------------------------------------------


async def test_enable_is_refused_before_set_output() -> None:
    psu, _ = await _make(_Psu)
    with pytest.raises(InterlockError, match="setpoints") as caught:
        await psu.precheck("enable_output", {})
    assert caught.value.hint and "set_output" in caught.value.hint
    with pytest.raises(InterlockError, match="setpoints"):
        await psu.invoke("enable_output")
    assert await psu.read("output_enabled") is False
    await psu.invoke("set_output", {"voltage_v": 5, "current_limit_a": 1})
    await psu.precheck("enable_output", {})
    await psu.invoke("enable_output")
    assert await psu.read("output_enabled") is True


async def test_setpoints_from_before_a_reconnect_must_be_given_again() -> None:
    psu, clock = await _make(_Psu)
    await psu.invoke("set_output", {"voltage_v": 24, "current_limit_a": 2})
    await psu.disconnect()
    await psu.connect()  # the next user, as far as the instrument can tell
    # What the earlier user left in the instrument can be seen ...
    assert await psu.read("target_voltage_v") == 24
    assert await psu.read("current_limit_a") == 2
    # ... but does not reach a load unseen.
    with pytest.raises(InterlockError, match="on this connection"):
        await psu.precheck("enable_output", {})
    with pytest.raises(InterlockError, match="on this connection"):
        await psu.invoke("enable_output")
    assert await psu.read("output_enabled") is False
    await psu.invoke("set_output", {"voltage_v": 5, "current_limit_a": 1})
    await psu.invoke("enable_output")
    clock.advance(1)
    assert await _volts(psu) == pytest.approx(5.0)


async def test_setpoints_are_stored_while_off_and_reach_the_load_when_enabled() -> None:
    psu, clock = await _make(_Psu)
    await psu.invoke("set_output", {"voltage_v": 12, "current_limit_a": 1})
    assert await psu.read("target_voltage_v") == 12
    assert await psu.read("current_limit_a") == 1
    assert await psu.read("output_mode") == "off"
    clock.advance(5)
    assert await _volts(psu) == 0.0  # nothing is energised yet
    assert await psu.read("output_voltage_v") == pytest.approx(0, abs=0.01)
    assert await psu.read("output_current_a") == 0
    await psu.invoke("enable_output")
    await psu.invoke("enable_output")  # idempotent
    assert await psu.read("output_enabled") is True
    clock.advance(0.02)  # one time constant of the output stage
    assert await _volts(psu) == pytest.approx(12 * (1 - math.exp(-1)))
    clock.advance(1)
    assert await psu.read("output_mode") == "cv"
    assert await psu.read("output_voltage_v") == pytest.approx(12, abs=0.01)
    assert await psu.read("output_current_a") == pytest.approx(0.12, abs=0.002)
    # Once on, a new setpoint reaches the load at once.
    await psu.invoke("set_output", {"voltage_v": 5, "current_limit_a": 1})
    clock.advance(1)
    assert await psu.read("output_voltage_v") == pytest.approx(5, abs=0.01)
    assert await psu.read("output_current_a") == pytest.approx(0.05, abs=0.002)


async def test_a_heavy_load_puts_the_output_into_constant_current() -> None:
    psu, clock = await _make(_Psu)
    await psu.invoke("set_output", {"voltage_v": 10, "current_limit_a": 0.5})
    await psu.invoke("enable_output")
    clock.advance(1)
    await psu.read("output_voltage_v")
    psu.sim_load_ohm = 4.0  # would draw 2.5 A at 10 V
    clock.advance(1)
    assert await psu.read("output_mode") == "cc"
    assert await psu.read("output_current_a") == pytest.approx(0.5, abs=0.002)
    assert await psu.read("output_voltage_v") == pytest.approx(2.0, abs=0.01)
    # Driving a set current: the current as the limit, the highest voltage the load may see as voltage.
    await psu.invoke("set_output", {"voltage_v": 30, "current_limit_a": 2})
    clock.advance(1)
    assert await psu.read("output_mode") == "cc"
    assert await psu.read("output_current_a") == pytest.approx(2.0, abs=0.002)
    assert await _volts(psu) == pytest.approx(8.0)


async def test_short_circuit_and_open_terminals() -> None:
    psu, clock = await _make(_Psu, load_resistance_ohm=0.0)
    await psu.invoke("set_output", {"voltage_v": 12, "current_limit_a": 1.5})
    await psu.invoke("enable_output")
    clock.advance(1)
    assert await psu.read("output_mode") == "cc"
    assert await _volts(psu) == pytest.approx(0.0)
    assert await psu.read("output_current_a") == pytest.approx(1.5, abs=0.002)
    await psu.invoke("set_output", {"voltage_v": 0, "current_limit_a": 1.5})
    clock.advance(1)
    assert await psu.read("output_current_a") == pytest.approx(0, abs=0.002)  # 0 V drives no current
    psu.sim_load_ohm = None  # nothing connected
    await psu.invoke("set_output", {"voltage_v": 12, "current_limit_a": 1.5})
    clock.advance(1)
    assert await psu.read("output_mode") == "cv"
    assert await _volts(psu) == pytest.approx(12.0)
    assert await psu.read("output_current_a") == 0


async def test_disable_keeps_setpoints_and_the_capacitors_discharge_slowly() -> None:
    psu, clock = await _make(_Psu)
    await psu.invoke("set_output", {"voltage_v": 24, "current_limit_a": 2})
    await psu.invoke("enable_output")
    clock.advance(1)
    await psu.invoke("disable_output")
    await psu.invoke("disable_output")  # idempotent
    assert await psu.read("output_enabled") is False
    assert await psu.read("output_mode") == "off"
    assert await psu.read("output_current_a") == 0  # the output is open at once ...
    assert await _volts(psu) == pytest.approx(24.0)  # ... but its capacitors are still charged
    clock.advance(2)  # one time constant of the bleeder
    assert await _volts(psu) == pytest.approx(24 * math.exp(-1))
    clock.advance(20)
    assert await psu.read("output_voltage_v") == pytest.approx(0, abs=0.01)
    assert await psu.read("target_voltage_v") == 24
    assert await psu.read("current_limit_a") == 2
    await psu.invoke("enable_output")  # setpoints given on this connection may be applied again
    clock.advance(1)
    assert await _volts(psu) == pytest.approx(24.0)
    await psu.stop()
    await psu.stop()
    assert await psu.read("output_enabled") is False
    assert await psu.read("target_voltage_v") == 24


async def test_setpoints_beyond_the_ratings_are_refused() -> None:
    psu, _ = await _make(_Psu)
    for params in ({"voltage_v": 40, "current_limit_a": 1}, {"voltage_v": -5, "current_limit_a": 1}):
        with pytest.raises(InvalidParametersError, match="unipolar"):
            await psu.invoke("set_output", params)
        with pytest.raises(InvalidParametersError, match="range"):
            await psu.precheck("set_output", params)
    with pytest.raises(InvalidParametersError, match="rating") as caught:
        await psu.invoke("set_output", {"voltage_v": 5, "current_limit_a": 6})
    assert caught.value.hint and "5 A" in caught.value.hint
    assert await psu.read("target_voltage_v") == 0
    # Nothing was stored, so the output still cannot be enabled.
    with pytest.raises(InterlockError):
        await psu.invoke("enable_output")
    await psu.invoke("set_output", {"voltage_v": 30, "current_limit_a": 5})  # the ratings themselves


async def test_a_bipolar_supply_is_a_matter_of_options() -> None:
    psu, clock = await _make(_Psu, min_voltage_v=-60.0, max_voltage_v=60.0, max_current_a=10.0)
    await psu.invoke("set_output", {"voltage_v": 48, "current_limit_a": 8})
    await psu.invoke("set_output", {"voltage_v": -12, "current_limit_a": 0.05})
    await psu.invoke("enable_output")
    clock.advance(1)
    # The 100 ohm load would draw 0.12 A: limited to 0.05 A, at the polarity that was asked for.
    assert await psu.read("output_mode") == "cc"
    assert await _volts(psu) == pytest.approx(-5.0)
    assert await psu.read("output_current_a") == pytest.approx(-0.05, abs=0.002)
    with pytest.raises(InvalidParametersError, match="range") as caught:
        await psu.invoke("set_output", {"voltage_v": -61, "current_limit_a": 1})
    assert "unipolar" not in caught.value.message


# -- signal I/O ------------------------------------------------------------------


async def test_io_channels_lists_every_line_with_its_label() -> None:
    daq, _ = await _make(_Daq)
    lines = {line["channel"]: line for line in await daq.read("io_channels")}
    assert set(lines) == {"ai0", "ai1", "ao0", "di0", "di1", "do0", "do1"}
    assert lines["ao0"] == {
        "channel": "ao0",
        "signal": "analog",
        "direction": "output",
        "label": "self-test cable to ai0; nothing else is connected",
    }
    assert lines["do1"]["label"] is None  # unknown equipment
    # The list is a copy: what a caller does to it does not rewire the board.
    (await daq.read("io_channels"))[0]["direction"] = "output"
    assert (await daq.read("io_channels"))[0]["direction"] == "input"


async def test_outputs_are_seen_through_the_loopback() -> None:
    daq, _ = await _make(_Daq)
    assert (await daq.invoke("read_analog_input", {"channel": "ai0"}))["voltage_v"] == pytest.approx(
        0, abs=0.005
    )
    await daq.invoke("write_analog_output", {"channel": "ao0", "voltage_v": 2.5})
    assert (await daq.invoke("read_analog_input", {"channel": "ai0"}))["voltage_v"] == pytest.approx(
        2.5, abs=0.005
    )
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True})
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": True}
    # Inputs without a cable read what the test injects.
    assert await daq.invoke("read_digital_input", {"channel": "di1"}) == {"is_on": False}
    daq.sim_digital_inputs["di1"] = True
    daq.sim_analog_inputs["ai1"] = -3.0
    assert await daq.invoke("read_digital_input", {"channel": "di1"}) == {"is_on": True}
    assert (await daq.invoke("read_analog_input", {"channel": "ai1"}))["voltage_v"] == pytest.approx(
        -3.0, abs=0.005
    )


async def test_an_analog_input_saturates_at_the_end_of_its_range() -> None:
    daq, _ = await _make(_Daq)
    daq.sim_analog_inputs["ai1"] = 50.0
    assert await daq.invoke("read_analog_input", {"channel": "ai1"}) == {"voltage_v": 10.0}
    daq.sim_analog_inputs["ai1"] = -50.0
    assert await daq.invoke("read_analog_input", {"channel": "ai1"}) == {"voltage_v": -10.0}
    narrow, _ = await _make(_Daq, analog_input_range_v=[0, 5])
    narrow.sim_analog_inputs["ai1"] = 7.0
    assert await narrow.invoke("read_analog_input", {"channel": "ai1"}) == {"voltage_v": 5.0}


async def test_a_pulse_returns_at_once_and_ends_by_itself() -> None:
    daq, clock = await _make(_Daq)
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True, "pulse_s": 10})
    assert clock.t == 0.0  # the command does not wait for the pulse
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": True}
    clock.advance(9.99)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": True}
    clock.advance(0.01)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": False}
    assert daq.sim_pulses == {}
    assert daq.sim_digital_outputs["do0"] is False


async def test_a_pulse_ends_in_the_opposite_of_the_pulsed_state() -> None:
    daq, clock = await _make(_Daq)
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True})
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": False, "pulse_s": 5})
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": False}
    clock.advance(5)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": True}
    # Whatever the line was before: an "on" pulse on a line that was already on ends with it off.
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True, "pulse_s": 5})
    clock.advance(5)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": False}
    # A pulse ends on time even if the line is next touched much later, and by another command.
    await daq.invoke("write_digital_output", {"channel": "do1", "is_on": True, "pulse_s": 2})
    clock.advance(3600)
    await daq.invoke("write_digital_output", {"channel": "do1", "is_on": True, "pulse_s": 2})
    clock.advance(2)
    await daq.invoke("read_digital_input", {"channel": "di0"})
    assert daq.sim_digital_outputs["do1"] is False


async def test_writing_again_during_a_pulse_keeps_the_new_state() -> None:
    daq, clock = await _make(_Daq)
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True, "pulse_s": 10})
    clock.advance(3)
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True})
    assert daq.sim_pulses == {}
    clock.advance(20)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": True}


async def test_a_pulse_written_during_a_pulse_replaces_it_and_still_releases_the_line() -> None:
    # Two overlapping "on" pulses must not leave a relay energised for good: the second one
    # replaces the first and ends, like any pulse, in the opposite of the pulsed state.
    daq, clock = await _make(_Daq)
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True, "pulse_s": 10})
    clock.advance(4)
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True, "pulse_s": 10})
    clock.advance(9.9)  # the first pulse would have ended by now; the second keeps the line on
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": True}
    clock.advance(0.1)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": False}
    assert daq.sim_pulses == {}


async def test_set_outputs_safe_drives_every_output_off_and_ends_pulses() -> None:
    daq, clock = await _make(_Daq)
    await daq.invoke("write_analog_output", {"channel": "ao0", "voltage_v": 7})
    await daq.invoke("write_digital_output", {"channel": "do1", "is_on": True})
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True})
    # A pulse that would switch do0 back on when it ends.
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": False, "pulse_s": 5})
    await daq.invoke("set_outputs_safe")
    await daq.invoke("set_outputs_safe")
    assert daq.sim_pulses == {}
    clock.advance(10)
    assert await daq.invoke("read_digital_input", {"channel": "di0"}) == {"is_on": False}
    assert daq.sim_digital_outputs == {"do0": False, "do1": False}
    assert daq.sim_analog_outputs == {"ao0": 0.0}
    await daq.invoke("write_digital_output", {"channel": "do1", "is_on": True, "pulse_s": 30})
    await daq.invoke("write_analog_output", {"channel": "ao0", "voltage_v": -4})
    await daq.stop()
    await daq.stop()
    assert daq.sim_digital_outputs == {"do0": False, "do1": False}
    assert daq.sim_analog_outputs == {"ao0": 0.0}
    assert daq.sim_pulses == {}


async def test_safe_states_are_what_the_options_say() -> None:
    daq, _ = await _make(_Daq, safe_outputs={"do1": True, "ao0": 1.5})  # do1: a normally-open vent
    assert daq.sim_digital_outputs == {"do0": False, "do1": True}
    assert daq.sim_analog_outputs == {"ao0": 1.5}
    await daq.invoke("write_digital_output", {"channel": "do1", "is_on": False})
    await daq.invoke("write_digital_output", {"channel": "do0", "is_on": True})
    await daq.invoke("write_analog_output", {"channel": "ao0", "voltage_v": 9})
    await daq.stop()
    assert daq.sim_digital_outputs == {"do0": False, "do1": True}
    assert daq.sim_analog_outputs == {"ao0": 1.5}


async def test_lines_of_the_wrong_kind_or_direction_are_refused() -> None:
    daq, _ = await _make(_Daq)
    refused: list[tuple[str, dict[str, Any]]] = [
        ("read_analog_input", {"channel": "ao0"}),
        ("read_analog_input", {"channel": "di0"}),
        ("write_analog_output", {"channel": "ai0", "voltage_v": 1}),
        ("read_digital_input", {"channel": "do0"}),
        ("write_digital_output", {"channel": "di0", "is_on": True}),
        ("write_digital_output", {"channel": "relay9", "is_on": True}),
    ]
    for command, params in refused:
        with pytest.raises(InvalidParametersError, match="io_channels") as caught:
            await daq.invoke(command, params)
        assert caught.value.hint
        with pytest.raises(InvalidParametersError, match="io_channels"):
            await daq.precheck(command, params)
    for volts in (15, -10.5):
        with pytest.raises(InvalidParametersError, match="output range"):
            await daq.invoke("write_analog_output", {"channel": "ao0", "voltage_v": volts})
        with pytest.raises(InvalidParametersError, match="output range"):
            await daq.precheck("write_analog_output", {"channel": "ao0", "voltage_v": volts})
    assert daq.sim_analog_outputs == {"ao0": 0.0}
    assert daq.sim_digital_outputs == {"do0": False, "do1": False}


async def test_a_board_of_ones_own_is_a_matter_of_options() -> None:
    board, clock = await _make(
        _Daq,
        io_channels=[
            {"channel": "valve", "signal": "digital", "direction": "output", "label": "argon purge valve"},
            {"channel": "valve_open", "signal": "digital", "direction": "input"},
            {"channel": "heater", "signal": "analog", "direction": "output", "label": "heater power, 0-5 V"},
            {"channel": "heater_sense", "signal": "analog", "direction": "input"},
        ],
        loopback={"valve_open": "valve", "heater_sense": "heater"},
        analog_output_range_v=[0, 5],
    )
    assert [line["channel"] for line in await board.read("io_channels")] == [
        "valve",
        "valve_open",
        "heater",
        "heater_sense",
    ]
    assert (await board.read("io_channels"))[1]["label"] is None
    await board.invoke("write_digital_output", {"channel": "valve", "is_on": True, "pulse_s": 2})
    assert await board.invoke("read_digital_input", {"channel": "valve_open"}) == {"is_on": True}
    clock.advance(2)
    assert await board.invoke("read_digital_input", {"channel": "valve_open"}) == {"is_on": False}
    await board.invoke("write_analog_output", {"channel": "heater", "voltage_v": 5})
    assert (await board.invoke("read_analog_input", {"channel": "heater_sense"}))[
        "voltage_v"
    ] == pytest.approx(5, abs=0.005)
    with pytest.raises(InvalidParametersError, match="output range"):
        await board.invoke("write_analog_output", {"channel": "heater", "voltage_v": 5.5})
    with pytest.raises(InvalidParametersError, match="io_channels"):
        await board.invoke("write_digital_output", {"channel": "do0", "is_on": True})


@pytest.mark.parametrize(
    "options",
    [
        {"io_channels": [{"channel": "x", "signal": "digital"}]},
        {"io_channels": [{"channel": "x", "signal": "analogue", "direction": "input"}]},
        {"io_channels": [{"channel": "x", "signal": "digital", "direction": "both"}]},
        {"io_channels": ["ai0", "ao0"]},
        {"io_channels": "ai0"},
        {"safe_outputs": {"di0": True}},
        {"safe_outputs": {"do9": True}},
        {"safe_outputs": {"do0": "off"}},
        {"safe_outputs": {"ao0": 12}},
        {"safe_outputs": ["do0"]},
        {"loopback": {"ai0": "do0"}},
        {"loopback": {"ai0": "ai1"}},
        {"loopback": {"ai0": ["ao0"]}},
        {"loopback": ["ai0", "ao0"]},
        {"analog_output_range_v": 10},
        {"analog_output_range_v": [10, -10]},
        {"analog_input_range_v": ["low", "high"]},
    ],
)
def test_options_that_do_not_describe_a_board_are_refused_at_creation(options: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError) as caught:
        _Daq("dev", options=options)
    assert caught.value.hint
    assert next(iter(options)) in caught.value.message


# -- stored programs -------------------------------------------------------------


async def test_programs_are_listed_with_descriptions() -> None:
    washer, _ = await _make(_Washer)
    listed = await washer.read("programs")
    assert [p["program_name"] for p in listed] == ["prime", "wash_96_3x", "hplc_gradient_10min"]
    assert all(p["description"] and p["estimated_duration_s"] > 0 for p in listed)
    assert await washer.read("active_program") is None
    assert await washer.read("program_remaining_s") is None


async def test_a_program_runs_to_the_end_and_refuses_a_second_start() -> None:
    washer, clock = await _make(_Washer)
    run = asyncio.ensure_future(
        washer.invoke("start_program", {"program_name": "prime", "run_label": "day 1"})
    )
    await _until(clock, 5)
    assert not run.done()
    assert await washer.read("active_program") == "prime"
    assert await washer.read("program_remaining_s") == pytest.approx(25.0)
    with pytest.raises(DeviceBusyError, match="already running") as caught:
        await washer.precheck("start_program", {"program_name": "wash_96_3x"})
    assert caught.value.hint and "stop_program" in caught.value.hint
    with pytest.raises(DeviceBusyError, match="already running"):
        await washer.invoke("start_program", {"program_name": "wash_96_3x"})
    assert await washer.read("active_program") == "prime"  # the refused start disturbed nothing
    result = await run
    assert result == {
        "run_id": "run-0001",
        "elapsed_s": 30.0,
        "artifact_uris": ["sim://dev/runs/run-0001-day_1/data.csv"],
    }
    assert clock.t == pytest.approx(30.0)  # it took the program's time, on the simulated clock
    assert await washer.read("active_program") is None
    assert await washer.read("program_remaining_s") is None
    assert washer.sim_active_program is None
    # The next run gets the next number.
    assert (await washer.invoke("start_program", {"program_name": "prime"}))["run_id"] == "run-0002"
    assert clock.t == pytest.approx(60.0)


async def test_samples_set_the_run_length_and_name_the_data() -> None:
    washer, clock = await _make(_Washer)
    result = await washer.invoke(
        "start_program",
        {
            "program_name": "hplc_gradient_10min",
            "parameters": {"flow_ml_min": 0.8},
            "samples": [{"sample_id": "S-1", "position": "A1"}, {"sample_id": "S/2", "volume_ul": 5}],
        },
    )
    assert result["elapsed_s"] == 1200.0
    assert clock.t == pytest.approx(1200.0)
    assert result["artifact_uris"] == ["sim://dev/runs/run-0001/S-1.csv", "sim://dev/runs/run-0001/S_2.csv"]
    # The settings of the run are on record: what is stored, with what was overridden.
    assert washer.sim_run_parameters == {"flow_ml_min": 0.8, "column_temperature_c": 30.0}


async def test_requests_the_program_cannot_take_are_refused() -> None:
    washer, clock = await _make(_Washer)
    refused: list[tuple[dict[str, Any], str]] = [
        ({"program_name": "clean_everything"}, "no program"),
        ({"program_name": "wash_96_3x", "parameters": {"speed": 3}}, "no parameter"),
        ({"program_name": "wash_96_3x", "parameters": {"cycles": "three"}}, "must be like"),
        ({"program_name": "wash_96_3x", "parameters": {"cycles": 2.5}}, "must be like"),
        ({"program_name": "wash_96_3x", "parameters": {"cycles": True}}, "must be like"),
        ({"program_name": "prime", "samples": [{"sample_id": "x"}]}, "takes no sample list"),
        ({"program_name": "hplc_gradient_10min"}, "needs a sample list"),
    ]
    for params, message in refused:
        with pytest.raises(InvalidParametersError, match=message) as caught:
            await washer.invoke("start_program", params)
        assert caught.value.hint
        with pytest.raises(InvalidParametersError, match=message):
            await washer.precheck("start_program", params)
    assert await washer.read("active_program") is None
    assert washer.sim_run_count == 0
    assert clock.t == 0.0
    # A whole number is fine where the stored value is a float, and a float that is whole where
    # it is an integer.
    await washer.precheck(
        "start_program",
        {"program_name": "wash_96_3x", "parameters": {"cycles": 5.0, "dispense_volume_ul": 250}},
    )
    await washer.invoke("start_program", {"program_name": "wash_96_3x", "parameters": {"cycles": 5}})
    assert washer.sim_run_parameters == {"cycles": 5, "dispense_volume_ul": 300.0}


async def test_a_front_panel_run_blocks_start_program() -> None:
    washer, clock = await _make(_Washer)
    washer.sim_active_program = "service_rinse"
    washer.sim_run_started_at = clock.now()
    washer.sim_run_duration_s = 20.0
    washer.sim_run_id = None
    assert await washer.read("active_program") == "service_rinse"
    clock.advance(5)
    assert await washer.read("program_remaining_s") == pytest.approx(15.0)
    with pytest.raises(DeviceBusyError, match="service_rinse"):
        await washer.precheck("start_program", {"program_name": "prime"})
    with pytest.raises(DeviceBusyError, match="service_rinse"):
        await washer.invoke("start_program", {"program_name": "prime"})
    clock.advance(15)
    assert await washer.read("active_program") is None
    assert await washer.read("program_remaining_s") is None
    await washer.precheck("start_program", {"program_name": "prime"})
    assert (await washer.invoke("start_program", {"program_name": "prime"}))["run_id"] == "run-0001"


async def test_cancelling_start_program_aborts_the_run() -> None:
    washer, clock = await _make(_Washer)
    run = asyncio.ensure_future(washer.invoke("start_program", {"program_name": "wash_96_3x"}))
    await _until(clock, 10)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await washer.read("active_program") is None
    assert await washer.read("program_remaining_s") is None
    assert washer.sim_run_duration_s == pytest.approx(10.0)  # the run ended here, not after its 120 s
    assert washer.sim_runs_aborted == {}  # nobody is left to be told
    assert clock.t == pytest.approx(10.0)
    await washer.invoke("start_program", {"program_name": "prime"})  # the instrument is free again


async def test_stop_program_aborts_and_start_program_reports_it() -> None:
    washer, clock = await _make(_Washer)
    run = asyncio.ensure_future(washer.invoke("start_program", {"program_name": "wash_96_3x"}))
    await _until(clock, 10)
    await washer.invoke("stop_program")
    await washer.invoke("stop_program")  # idempotent
    assert await washer.read("active_program") is None
    with pytest.raises(CommandStoppedError, match="was stopped after 10 s of 120 s") as caught:
        await run
    assert caught.value.code == "stopped"
    assert caught.value.hint
    assert clock.t == pytest.approx(10.0)  # the waiting command gave up at once
    assert washer.sim_runs_aborted == {}
    await washer.stop()
    await washer.stop()
    # stop() aborts a run just the same.
    run = asyncio.ensure_future(washer.invoke("start_program", {"program_name": "prime"}))
    await _until(clock, 14)
    await washer.stop()
    with pytest.raises(CommandStoppedError, match="was stopped after 4 s of 30 s"):
        await run
    assert await washer.read("active_program") is None


async def test_an_abort_ends_the_waiting_command_within_a_second_however_long_the_run() -> None:
    # A stop_program that goes through a Lab runs next to the start_program that is waiting and
    # does not cancel it: that command has to notice the abort itself, and until it does it holds
    # the device.  So it looks once a second, like a driver polling its instrument, however long
    # the run - not once in a two-hundredth of ten hours.
    washer, clock = await _make(
        _Washer,
        device_id="washer",
        programs=[
            {"program_name": "overnight", "duration_s": 36_000},
            {"program_name": "blank", "duration_s": 0},
        ],
    )
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("bench")
    lab.add_device(washer)
    async with lab:
        run = await lab.submit("washer", "start_program", {"program_name": "overnight"}, ctx=ctx)
        await _until(clock, 5)
        assert clock.t == pytest.approx(5.0)  # only the waiting command moves this clock
        assert run.state.value == "running"
        stop = await lab.execute("washer", "stop_program", ctx=ctx)
        assert stop.state is JobState.SUCCEEDED
        stopped_at = clock.t  # the command kept looking while the lab dealt with the stop
        await run.wait(5)
        assert run.state is JobState.CANCELLED  # never reported as finished, and not a failure
        assert run.error is not None
        assert run.error["code"] == "stopped"
        assert clock.t - stopped_at <= 1.0  # one more look at most, not 180 s until the next one
        # The instrument is idle and the device is free: the next program starts at once.
        following = await lab.execute("washer", "start_program", {"program_name": "blank"}, ctx=ctx)
        assert following.state is JobState.SUCCEEDED
        assert clock.t - stopped_at <= 1.0


async def test_stop_after_the_end_does_not_turn_a_finished_run_into_an_abort() -> None:
    washer, clock = await _make(_Washer)
    run = asyncio.ensure_future(washer.invoke("start_program", {"program_name": "prime"}))
    await _until(clock, 30)
    assert not run.done()  # its time is up, but the waiting command has not looked yet
    assert await washer.read("active_program") is None
    await washer.stop()
    await washer.invoke("stop_program")
    assert (await run)["elapsed_s"] == 30.0
    assert washer.sim_runs_aborted == {}


async def test_a_finished_run_is_not_reported_as_aborted_when_the_instrument_has_moved_on() -> None:
    washer, clock = await _make(_Washer)
    run = asyncio.ensure_future(washer.invoke("start_program", {"program_name": "prime"}))
    await _until(clock, 30)
    assert not run.done()
    # Before the waiting command looks again, somebody starts a rinse at the front panel ...
    washer.sim_active_program = "service_rinse"
    washer.sim_run_started_at = clock.now()
    washer.sim_run_duration_s = 20.0
    washer.sim_run_id = None
    # ... which is no reason to call the run that ran its 30 s aborted,
    assert (await run) == {
        "run_id": "run-0001",
        "elapsed_s": 30.0,
        "artifact_uris": ["sim://dev/runs/run-0001/data.csv"],
    }
    # and returning must not wipe the rinse off the instrument.
    assert await washer.read("active_program") == "service_rinse"
    await washer.invoke("stop_program")
    assert await washer.read("active_program") is None
    assert washer.sim_runs_aborted == {}  # a front-panel run has no command waiting to be told


async def test_cancelling_a_command_whose_run_is_over_leaves_the_next_run_alone() -> None:
    washer, clock = await _make(_Washer)
    run = asyncio.ensure_future(washer.invoke("start_program", {"program_name": "prime"}))
    await _until(clock, 30)
    washer.sim_active_program = "service_rinse"
    washer.sim_run_started_at = clock.now()
    washer.sim_run_duration_s = 20.0
    washer.sim_run_id = None
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    # Cancelling aborts the command's own run - which is over - and not whatever runs now.
    assert await washer.read("active_program") == "service_rinse"
    assert await washer.read("program_remaining_s") == pytest.approx(20.0)
    assert washer.sim_runs_aborted == {}


@pytest.mark.parametrize(
    "programs",
    [
        [{"name": "rinse", "duration_s": 5}],
        [{"program_name": "rinse"}],
        [{"program_name": "rinse", "duration_s": "long"}],
        [{"program_name": "rinse", "duration_s": -1}],
        [{"program_name": "rinse", "duration_s": 5, "parameters": ["cycles"]}],
        ["rinse"],
        {"rinse": 5},
    ],
)
def test_programs_that_cannot_be_described_are_refused_at_creation(programs: Any) -> None:
    with pytest.raises(ConfigurationError, match="programs") as caught:
        _Washer("dev", options={"programs": programs})
    assert caught.value.hint


async def test_programs_of_ones_own_are_a_matter_of_options() -> None:
    washer, clock = await _make(
        _Washer,
        programs=[
            {"program_name": "rinse", "duration_s": 5, "parameters": {"valve": "A", "soak": False}},
            {"program_name": "blank", "duration_s": 0},
        ],
    )
    assert await washer.read("programs") == [
        {"program_name": "rinse", "description": None, "estimated_duration_s": 5.0},
        {"program_name": "blank", "description": None, "estimated_duration_s": 0.0},
    ]
    with pytest.raises(InvalidParametersError, match="no program"):
        await washer.invoke("start_program", {"program_name": "prime"})
    with pytest.raises(InvalidParametersError, match="must be like"):
        await washer.invoke("start_program", {"program_name": "rinse", "parameters": {"soak": 1}})
    result = await washer.invoke(
        "start_program", {"program_name": "rinse", "parameters": {"valve": "B", "soak": True}}
    )
    assert result["elapsed_s"] == 5.0
    assert clock.t == pytest.approx(5.0)
    assert (await washer.invoke("start_program", {"program_name": "blank"}))["elapsed_s"] == 0.0
    assert clock.t == pytest.approx(5.0)


# -- raw passthrough -------------------------------------------------------------


async def test_raw_command_is_opt_in() -> None:
    scpi, _ = await _make(_Scpi)
    assert "send_raw_command" not in scpi.commands
    with pytest.raises(UnknownCommandError):
        await scpi.invoke("send_raw_command", {"message": "*IDN?"})
    assert scpi.sim_raw_log == []


async def test_raw_queries_are_answered_and_errors_queue_up() -> None:
    scpi, clock = await _make(_Scpi)
    scpi.enable_commands(["send_raw_command"])
    reply = await scpi.invoke("send_raw_command", {"message": "*IDN?"})
    assert reply == {"response": "labmux,Simulated Instrument,SIM-0001,1.0"}
    assert clock.t == pytest.approx(0.01)  # a reply takes its 10 ms on the simulated clock
    assert await scpi.invoke("send_raw_command", {"message": "*STB?"}) == {"response": "0"}
    assert await scpi.invoke("send_raw_command", {"message": "VOLT 5", "read_response": False}) == {
        "response": None
    }
    assert clock.t == pytest.approx(0.02)  # nothing to wait for when no reply is read
    assert await scpi.invoke("send_raw_command", {"message": "*STB?"}) == {"response": "4"}  # error queued
    assert await scpi.invoke("send_raw_command", {"message": "SYST:ERR?"}) == {
        "response": '-113,"Undefined header"'
    }
    assert await scpi.invoke("send_raw_command", {"message": "syst:err?"}) == {"response": '0,"No error"'}
    assert await scpi.invoke("send_raw_command", {"message": "*STB?"}) == {"response": "0"}
    assert scpi.sim_raw_log == ["*IDN?", "*STB?", "VOLT 5", "*STB?", "SYST:ERR?", "syst:err?", "*STB?"]
    # Common commands are known, with or without arguments; *CLS empties the queue.
    for message in ("FOO", "BAR 1", "*ESE 32", "*SRE 0", "*OPC", "*WAI", " *RST "):
        await scpi.invoke("send_raw_command", {"message": message, "read_response": False})
    assert scpi.sim_raw_errors == ['-113,"Undefined header"'] * 2
    await scpi.invoke("send_raw_command", {"message": "*CLS", "read_response": False})
    assert scpi.sim_raw_errors == []
    assert await scpi.invoke("send_raw_command", {"message": "*OPC?"}) == {"response": "1"}


async def test_a_raw_command_without_a_reply_times_out() -> None:
    scpi, clock = await _make(_Scpi)
    scpi.enable_commands(["send_raw_command"])
    with pytest.raises(CommandTimeoutError, match="no reply") as caught:
        await scpi.invoke("send_raw_command", {"message": "*RST", "timeout_s": 2})
    assert clock.t == pytest.approx(2.0)  # it waited for the whole timeout, on the simulated clock
    assert caught.value.hint and "do not simply send it again" in caught.value.hint
    assert scpi.sim_raw_log == ["*RST"]  # the message was sent all the same
    assert scpi.sim_raw_errors == []  # and *RST is a known command
    with pytest.raises(CommandTimeoutError):
        await scpi.invoke("send_raw_command", {"message": "OUTP ON"})
    assert clock.t == pytest.approx(7.0)  # the default timeout is 5 s
    assert scpi.sim_raw_errors == ['-113,"Undefined header"']
    await scpi.stop()
    await scpi.stop()
    assert scpi.sim_raw_errors == ['-113,"Undefined header"']  # there is nothing to stop


async def test_a_reply_that_takes_longer_than_the_timeout_is_a_timeout() -> None:
    scpi, clock = await _make(_Scpi)
    scpi.enable_commands(["send_raw_command"])
    with pytest.raises(CommandTimeoutError, match="no reply"):
        await scpi.invoke("send_raw_command", {"message": "*IDN?", "timeout_s": 0.001})
    assert clock.t == pytest.approx(0.001)
    assert await scpi.invoke("send_raw_command", {"message": "*IDN?", "timeout_s": 0.01}) == {
        "response": "labmux,Simulated Instrument,SIM-0001,1.0"
    }
    assert clock.t == pytest.approx(0.011)


async def test_canned_replies_extend_the_instrument() -> None:
    # A terminator written into the phrase book is no part of the message, as it is none of a message sent.
    scpi, _ = await _make(_Scpi, raw_replies={"MEAS:VOLT?\n": "4.999", "OUTP ON": None})
    scpi.enable_commands(["send_raw_command"])
    assert await scpi.invoke("send_raw_command", {"message": "MEAS:VOLT?"}) == {"response": "4.999"}
    assert await scpi.invoke("send_raw_command", {"message": "MEAS:VOLT?\r\n"}) == {"response": "4.999"}
    assert scpi.sim_raw_errors == []
    await scpi.invoke("send_raw_command", {"message": "OUTP ON", "read_response": False})
    assert scpi.sim_raw_errors == []  # a known command, although it sends no reply
    with pytest.raises(CommandTimeoutError):
        await scpi.invoke("send_raw_command", {"message": "OUTP ON", "timeout_s": 0.5})
    scpi.sim_raw_replies["MEAS:CURR?"] = "0.120"  # the state is the instrument's phrase book
    assert await scpi.invoke("send_raw_command", {"message": "MEAS:CURR?"}) == {"response": "0.120"}
    with pytest.raises(ConfigurationError, match="raw_replies") as caught:
        _Scpi("dev", options={"raw_replies": ["*IDN?"]})
    assert caught.value.hint


# -- real (scaled) time ----------------------------------------------------------


@pytest.mark.parametrize("time_scale", [2_000.0, 50_000.0])
async def test_time_scale_changes_the_speed_and_nothing_else(time_scale: float) -> None:
    washer, _ = await _make(_Washer, manual=False, time_scale=time_scale)
    assert washer.clock.speed == time_scale
    started = washer.clock.now()
    result = await washer.invoke("start_program", {"program_name": "prime"})
    assert washer.clock.now() - started >= 30.0  # simulated seconds, whatever the speed
    assert result == {
        "run_id": "run-0001",
        "elapsed_s": 30.0,
        "artifact_uris": ["sim://dev/runs/run-0001/data.csv"],
    }

    def curve(seconds: float) -> float:
        return 100 + (AMBIENT - 100) * math.exp(-seconds / 15)

    ctl, _ = await _make(_Controller, manual=False, time_scale=time_scale)
    earliest = ctl.clock.now()
    await ctl.invoke("set_pressure", {"pressure_mbar": 100, "reference": "absolute"})
    latest = ctl.clock.now()
    await ctl.clock.sleep(30)
    before = ctl.clock.now()
    await ctl.read("pressure_mbar")
    after = ctl.clock.now()
    # The pressure is the closed form of the simulated time that has passed - however long the
    # machine took over each of these lines.
    assert curve(after - earliest) - 1e-6 <= ctl.sim_pressure_mbar <= curve(before - latest) + 1e-6
    assert before - latest >= 30.0


async def _running(device: Any, program: str) -> None:
    """Wait until ``program`` has begun on ``device``."""
    async with asyncio.timeout(10):
        while await device.read("active_program") != program:
            await asyncio.sleep(0.005)


async def test_cancelling_and_stopping_work_on_real_time() -> None:
    washer, _ = await _make(_Washer, manual=False, time_scale=100.0)
    samples = [{"sample_id": f"S-{n}"} for n in range(3)]  # 1800 simulated seconds: 18 real ones
    request = {"program_name": "hplc_gradient_10min", "samples": samples}
    run = asyncio.ensure_future(washer.invoke("start_program", request))
    await _running(washer, "hplc_gradient_10min")
    remaining = await washer.read("program_remaining_s")
    assert 0 < remaining < 1800
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await washer.read("active_program") is None
    assert washer.sim_run_duration_s <= washer.clock.now() - washer.sim_run_started_at

    run = asyncio.ensure_future(washer.invoke("start_program", request))
    await _running(washer, "hplc_gradient_10min")
    await washer.stop()
    stopped_at = washer.clock.now()
    with pytest.raises(CommandStoppedError, match="was stopped after"):
        await asyncio.wait_for(run, timeout=5)
    # The waiting command noticed at its next look (one simulated second), give or take what
    # the machine added.
    assert washer.clock.now() - stopped_at < 600
    assert await washer.read("active_program") is None


def test_nothing_in_these_modules_waits_on_real_time_or_runs_in_the_background() -> None:
    for mixin in _MIXINS:
        source = inspect.getsource(inspect.getmodule(mixin) or mixin)
        for forbidden in ("asyncio.sleep", "create_task", "ensure_future", "call_later", "time.monotonic"):
            assert forbidden not in source, f"{mixin.__name__}: {forbidden}"
