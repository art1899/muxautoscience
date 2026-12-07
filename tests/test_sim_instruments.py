"""The simulated instruments: conformance, specifications, interlocks, determinism.

Every instrument of :mod:`labmux.sim.instruments` must pass the conformance
kit, narrow its capabilities to a believable specification, refuse what the
real kind of instrument refuses - with a hint that names the command that
resolves it - and give the same data for the same seed.  Interlocks are
tested both ways: the refusal, and that it is lifted once the condition is
met.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from conftest import Approver
from labmux import CallContext, Lab
from labmux._builtins import BUILTINS
from labmux.capabilities import STANDARD
from labmux.capability import class_interface
from labmux.device import Device
from labmux.errors import ConfigurationError, InterlockError, InvalidParametersError, LabmuxError
from labmux.jobs import JobState
from labmux.model import Risk
from labmux.sim.base import SimClock, SimDevice, SimOptions
from labmux.sim.instruments import (
    SimBalance,
    SimBarcodeReader,
    SimBenchPowerSupply,
    SimCentrifuge,
    SimConductivityMeter,
    SimDaq,
    SimHeaterShaker,
    SimHotplateStirrer,
    SimHplc,
    SimImager,
    SimIncubator,
    SimLiquidHandler,
    SimMassFlowController,
    SimPeristalticPump,
    SimPhMeter,
    SimPlatePeeler,
    SimPlateReader,
    SimPlateSealer,
    SimPressureGauge,
    SimReagentDispenser,
    SimRobotArm,
    SimSelectorValve,
    SimSerialGadget,
    SimSpectrophotometer,
    SimSyringePump,
    SimThermocycler,
    SimThermometer,
    SimVacuumController,
)
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio

#: The instruments in the order of the brief (and of the "drivers" registry table).
INSTRUMENTS: list[tuple[str, type[SimDevice]]] = [
    ("sim.heater_shaker", SimHeaterShaker),
    ("sim.hotplate_stirrer", SimHotplateStirrer),
    ("sim.centrifuge", SimCentrifuge),
    ("sim.balance", SimBalance),
    ("sim.liquid_handler", SimLiquidHandler),
    ("sim.reagent_dispenser", SimReagentDispenser),
    ("sim.plate_reader", SimPlateReader),
    ("sim.spectrophotometer", SimSpectrophotometer),
    ("sim.imager", SimImager),
    ("sim.thermocycler", SimThermocycler),
    ("sim.incubator", SimIncubator),
    ("sim.syringe_pump", SimSyringePump),
    ("sim.peristaltic_pump", SimPeristalticPump),
    ("sim.selector_valve", SimSelectorValve),
    ("sim.ph_meter", SimPhMeter),
    ("sim.conductivity_meter", SimConductivityMeter),
    ("sim.power_supply", SimBenchPowerSupply),
    ("sim.mass_flow_controller", SimMassFlowController),
    ("sim.vacuum_controller", SimVacuumController),
    ("sim.pressure_gauge", SimPressureGauge),
    ("sim.thermometer", SimThermometer),
    ("sim.plate_sealer", SimPlateSealer),
    ("sim.plate_peeler", SimPlatePeeler),
    ("sim.barcode_reader", SimBarcodeReader),
    ("sim.robot_arm", SimRobotArm),
    ("sim.daq", SimDaq),
    ("sim.hplc", SimHplc),
    ("sim.serial_gadget", SimSerialGadget),
]

_PCR_SHORT = [
    {"steps": [{"temperature_c": 95, "hold_s": 5}, {"temperature_c": 60, "hold_s": 5}], "repeat_count": 2}
]

#: What check_driver runs on each instrument, in order (pick, then place).  Read-only commands without
#: required parameters (read_weight, read_barcode, read_ph ...) are run by the kit on its own.
EXERCISE: dict[type[SimDevice], dict[str, dict[str, Any]]] = {
    SimHeaterShaker: {
        "set_temperature": {"temperature_c": 37},
        "unlock_plate": {},
        "lock_plate": {},
        "start_shaking": {"speed_rpm": 500, "duration_s": 2},
    },
    SimHotplateStirrer: {
        "set_temperature": {"temperature_c": 50},
        "start_stirring": {"speed_rpm": 300, "duration_s": 2},
    },
    SimCentrifuge: {
        "present_bucket": {"bucket_index": 2},
        "open_door": {},
        "close_door": {},
        "lock_door": {},
        "unlock_door": {},
        "spin": {"duration_s": 5, "speed_rpm": 2000},
    },
    SimBalance: {"tare": {}, "zero": {}},
    SimLiquidHandler: {
        "load_labware": {"slot": "3", "labware_type": "plate_384_flat_112ul"},
        "remove_labware": {"slot": "3"},
        "pick_up_tips": {"slot": "1"},
        "aspirate": {"slot": "2", "wells": ["A1"], "volume_ul": 50},
        "dispense": {"slot": "2", "wells": ["B1"], "volume_ul": 20},
        "drop_tips": {},
        "transfer": {
            "source_slot": "2",
            "source_wells": ["A2"],
            "dest_slot": "2",
            "dest_wells": ["B2"],
            "volume_ul": 50,
        },
    },
    SimReagentDispenser: {
        "prime_dispenser": {"volume_ul": 6000, "channel_index": 1},
        "dispense_plate": {"volume_ul": 50, "plate_format": 96, "columns": [1, 2]},
        "purge_dispenser": {"channel_index": 1},
    },
    SimPlateReader: {
        "set_temperature": {"temperature_c": 30},
        "open_door": {},
        "close_door": {},
        "lock_door": {},
        "unlock_door": {},
        "unlock_plate": {},
        "lock_plate": {},
        "start_shaking": {"speed_rpm": 300, "duration_s": 2},
        "read_absorbance": {"wavelengths_nm": [450], "wells": ["A1", "B1"]},
        "read_fluorescence": {"excitation_nm": 485, "emission_nm": 535, "wells": ["A1"]},
        "read_luminescence": {"wells": ["A1"], "integration_time_s": 0.1},
    },
    SimSpectrophotometer: {
        "measure_blank": {},
        "measure_absorbance": {"wavelengths_nm": [260, 280], "cell_index": 2},
        "measure_spectrum": {"start_nm": 400, "end_nm": 420, "step_nm": 5, "cell_index": 2},
    },
    SimImager: {
        "capture_image": {"well": "A1", "optical_channel": "gfp", "objective": "10x", "autofocus": True}
    },
    SimThermocycler: {
        "open_door": {},
        "close_door": {},
        "lock_door": {},
        "unlock_door": {},
        "run_profile": {"stages": _PCR_SHORT, "lid_temperature_c": 105},
    },
    SimIncubator: {
        "set_temperature": {"temperature_c": 37},
        "set_atmosphere": {"co2_pct": 5, "humidity_pct": 90},
        "open_door": {},
        "close_door": {},
        "lock_door": {},
        "unlock_door": {},
    },
    SimSyringePump: {
        "set_valve_position": {"position": "reservoir"},
        "withdraw": {"volume_ml": 1, "flow_rate_ml_min": 20},
        "infuse": {"volume_ml": 0.05, "flow_rate_ml_min": 20},
        "home_syringe": {},
    },
    SimPeristalticPump: {"start_pumping": {"flow_rate_ml_min": 10, "volume_ml": 1}},
    SimSelectorValve: {"set_valve_position": {"position": "buffer"}},
    SimPhMeter: {"calibrate_ph": {"buffer_ph": 7.0, "point_index": 1}},
    SimConductivityMeter: {"calibrate_conductivity": {"standard_ms_cm": 1.413}},
    SimBenchPowerSupply: {"set_output": {"voltage_v": 5, "current_limit_a": 0.1}, "enable_output": {}},
    SimMassFlowController: {"set_flow_rate": {"flow_rate_sccm": 200}},
    SimVacuumController: {"set_pressure": {"pressure_mbar": 500, "reference": "absolute"}, "vent": {}},
    SimPressureGauge: {},
    SimThermometer: {},
    SimPlateSealer: {"seal_plate": {"temperature_c": 170, "duration_s": 2}},
    SimPlatePeeler: {"peel_plate": {"adhesion_time_s": 2}},
    SimBarcodeReader: {},
    SimRobotArm: {
        "pick_up_labware": {"source": "hotel_1_shelf_1"},
        "place_labware": {"destination": "reader_drawer"},
        "move_labware": {"source": "reader_drawer", "destination": "hotel_1_shelf_1"},
        "move_to_safe_position": {},
    },
    SimDaq: {
        "read_analog_input": {"channel": "ai1"},
        "read_digital_input": {"channel": "di1"},
        "write_analog_output": {"channel": "ao0", "voltage_v": 2.5},
        "write_digital_output": {"channel": "do0", "is_on": True},
    },
    SimHplc: {"start_program": {"program_name": "equilibrate"}},
    SimSerialGadget: {},
}

#: Commands that the kit cannot run twice on purpose (the state the first run leaves refuses the second).
NOT_CANCELLABLE_TWICE = {"pick_up_tips", "pick_up_labware", "place_labware", "move_labware"}


async def _poll(condition: Callable[[], Awaitable[bool]], *, limit_s: float = 10.0) -> None:
    """Wait (real time, in small steps) until ``condition`` holds."""
    async with asyncio.timeout(limit_s):
        while not await condition():
            await asyncio.sleep(0.002)


async def _connected(cls: type[SimDevice], **options: Any) -> Any:
    device = cls("dev", options={"seed": 1, "time_scale": 1000.0, **options})
    await device.connect()
    return device


# ---------------------------------------------------------------- the set


def test_the_registry_names_every_instrument_in_the_briefs_order() -> None:
    drivers = BUILTINS["drivers"]
    listed = [name for name in drivers if name.startswith("sim.")]
    assert listed == [name for name, _ in INSTRUMENTS]
    for name, cls in INSTRUMENTS:
        assert cls.driver == name
        assert drivers[name] == f"labmux.sim.instruments:{cls.__name__}"


def test_every_standard_capability_has_an_instrument() -> None:
    offered = {cap for _, cls in INSTRUMENTS for cap in cls("x").capabilities}
    standard = {cap.capability_id for cap in STANDARD}
    assert len(standard) == 32
    assert sorted(standard - offered) == []


@pytest.mark.parametrize(("name", "cls"), INSTRUMENTS, ids=[name for name, _ in INSTRUMENTS])
def test_each_instrument_describes_itself(name: str, cls: type[SimDevice]) -> None:
    device = cls("x")
    assert 0 < len(device.description) < 600
    assert device.description.isascii()
    assert (cls.__doc__ or "").isascii()
    assert cls.vendor == "labmux"
    assert cls.model.startswith("Simulated ")
    assert issubclass(cls.Options, SimOptions) and cls.Options is not SimOptions
    assert cls.Options.__doc__


# ---------------------------------------------------------------- conformance


@pytest.mark.parametrize(("name", "cls"), INSTRUMENTS, ids=[name for name, _ in INSTRUMENTS])
async def test_each_instrument_conforms(name: str, cls: type[SimDevice]) -> None:
    exercise = EXERCISE[cls]
    target: type[Device] | Device = cls
    options = {"seed": 3, "time_scale": 100_000.0 if cls is SimHplc else 1000.0}
    if cls is SimLiquidHandler:
        # One entry per command: the deck the commands work on is set up beforehand.
        handler = SimLiquidHandler("conformance", options=options)
        await handler.connect()
        await handler.invoke("load_labware", {"slot": "1", "labware_type": "tiprack_96_300ul"})
        await handler.invoke("load_labware", {"slot": "2", "labware_type": "plate_96_flat_360ul"})
        target = handler
    report = await check_driver(target, options=options, exercise=exercise)
    assert report.ok, report.summary()
    assert set(report.not_cancelled) <= NOT_CANCELLABLE_TWICE, report.summary()
    # Everything that acts was exercised, except the opt-in raw command, which is off by default.
    assert report.not_exercised == [], report.summary()


# ---------------------------------------------------------------- specifications

#: (instrument, command, parameters inside the capability's range but outside the instrument's).
BEYOND_SPEC: list[tuple[type[SimDevice], str, dict[str, Any]]] = [
    (SimHeaterShaker, "set_temperature", {"temperature_c": 120}),
    (SimHeaterShaker, "start_shaking", {"speed_rpm": 4000}),
    (SimHotplateStirrer, "set_temperature", {"temperature_c": 400}),
    (SimHotplateStirrer, "start_stirring", {"speed_rpm": 2000}),
    (SimCentrifuge, "spin", {"duration_s": 60, "speed_rpm": 6000}),
    (SimCentrifuge, "spin", {"duration_s": 60, "rcf_xg": 5000}),
    (SimBalance, "read_weight", {"timeout_s": 300}),
    (SimLiquidHandler, "aspirate", {"slot": "2", "wells": ["A1"], "volume_ul": 500}),
    (SimLiquidHandler, "load_labware", {"slot": "12", "labware_type": "plate_96_flat_360ul"}),
    (SimLiquidHandler, "load_labware", {"slot": "1", "labware_type": "tiprack_96_1000ul"}),
    (SimLiquidHandler, "drop_tips", {"slot": "12"}),
    (SimReagentDispenser, "dispense_plate", {"volume_ul": 3000, "plate_format": 96}),
    # No plate it takes has a well above 2000 uL: a larger limit would publish what it then refuses.
    (SimReagentDispenser, "dispense_plate", {"volume_ul": 2200, "plate_format": 96}),
    (SimReagentDispenser, "dispense_plate", {"volume_ul": 50, "plate_format": 24}),
    (SimPlateReader, "read_absorbance", {"wavelengths_nm": [200]}),
    (SimPlateReader, "set_temperature", {"temperature_c": 60}),
    (SimPlateReader, "read_fluorescence", {"excitation_nm": 485, "emission_nm": 535, "gain": 1000}),
    (SimSpectrophotometer, "measure_absorbance", {"wavelengths_nm": [150]}),
    (SimSpectrophotometer, "measure_blank", {"cell_index": 9}),
    (SimImager, "capture_image", {"exposure_s": 60}),
    (SimImager, "capture_image", {"objective": "100x"}),
    (SimThermocycler, "run_profile", {"stages": _PCR_SHORT, "lid_temperature_c": 120}),
    (SimIncubator, "set_atmosphere", {"co2_pct": 30}),
    (SimIncubator, "set_temperature", {"temperature_c": 60}),
    (SimSyringePump, "withdraw", {"volume_ml": 10, "flow_rate_ml_min": 10}),
    (SimSyringePump, "set_valve_position", {"position": "column_9"}),
    (SimPeristalticPump, "start_pumping", {"flow_rate_ml_min": 150}),
    (SimSelectorValve, "set_valve_position", {"position": "column_9"}),
    (SimPhMeter, "calibrate_ph", {"buffer_ph": 5.0}),
    (SimConductivityMeter, "calibrate_conductivity", {"standard_ms_cm": 5.0}),
    (SimBenchPowerSupply, "set_output", {"voltage_v": 40, "current_limit_a": 1}),
    (SimBenchPowerSupply, "set_output", {"voltage_v": -5, "current_limit_a": 1}),
    (SimMassFlowController, "set_flow_rate", {"flow_rate_sccm": 1500}),
    (SimVacuumController, "set_pressure", {"pressure_mbar": 1500, "reference": "absolute"}),
    (SimVacuumController, "set_pressure", {"pressure_mbar": 100, "reference": "gauge"}),
    (SimPlateSealer, "seal_plate", {"temperature_c": 220}),
    (SimPlatePeeler, "peel_plate", {"adhesion_time_s": 20}),
    (SimBarcodeReader, "read_barcode", {"timeout_s": 60}),
    (SimRobotArm, "move_labware", {"source": "freezer", "destination": "hotel_1_shelf_3"}),
    (SimDaq, "write_analog_output", {"channel": "ao0", "voltage_v": 12}),
    (SimDaq, "write_digital_output", {"channel": "di0", "is_on": True}),
]


@pytest.mark.parametrize(
    ("cls", "command", "params"),
    BEYOND_SPEC,
    ids=[f"{cls.driver}.{command}-{i}" for i, (cls, command, _) in enumerate(BEYOND_SPEC)],
)
def test_limits_narrow_the_capability(cls: type[SimDevice], command: str, params: dict[str, Any]) -> None:
    device = cls("x")
    # What the class publishes before its own limits are applied: the capability's ranges.
    capability_schema = class_interface(cls).commands[command].spec.params
    assert Draft202012Validator(capability_schema).is_valid(params), "the capability itself accepts it"
    with pytest.raises(InvalidParametersError):
        device.resolve(command, params)


# ---------------------------------------------------------------- interlocks


async def test_centrifuge_lid_must_be_shut_before_a_run() -> None:
    cf = await _connected(SimCentrifuge)
    await cf.invoke("open_door")
    for command, params in (
        ("spin", {"duration_s": 60, "speed_rpm": 2000}),
        ("present_bucket", {"bucket_index": 1}),
    ):
        with pytest.raises(InterlockError, match="lid is open") as refused:
            await cf.precheck(command, params)
        assert "close_door" in (refused.value.hint or "")
    await cf.invoke("close_door")
    await cf.precheck("spin", {"duration_s": 60, "speed_rpm": 2000})
    await cf.disconnect()


async def test_centrifuge_lid_stays_shut_until_the_rotor_is_at_rest() -> None:
    cf = await _connected(SimCentrifuge, time_scale=200.0)
    run = asyncio.ensure_future(cf.invoke("spin", {"duration_s": 600, "speed_rpm": 3000}))

    async def turning() -> bool:
        return bool(await cf.read("rotor_speed_rpm") > 500)

    await _poll(turning)
    for command in ("open_door", "unlock_door"):
        with pytest.raises(InterlockError, match="rotor is still turning") as refused:
            await cf.precheck(command, {})
        hint = refused.value.hint or ""
        assert "stop_spin" in hint and "rotor_at_rest" in hint
        assert command in hint  # what to call once the rotor is at rest: the command that was asked
    await cf.invoke("stop_spin")
    # Braking takes a while, and the lid stays shut all the time.
    with pytest.raises(InterlockError, match="rotor is still turning") as refused:
        await cf.precheck("open_door", {})
    # Nothing to stop any more: the hint says it is braking, not to call stop_spin (D5).
    assert "braking" in (refused.value.hint or "") and "stop_spin" not in (refused.value.hint or "")
    with pytest.raises(LabmuxError):
        await run  # a run ended by its stop command never reports success

    async def at_rest() -> bool:
        return bool(await cf.read("rotor_at_rest"))

    await _poll(at_rest)
    await cf.precheck("open_door", {})
    await cf.invoke("open_door")
    assert await cf.read("door_state") == "open"
    await cf.disconnect()


async def test_thermocycler_lid_interlock_holds_both_ways() -> None:
    tc = await _connected(SimThermocycler, time_scale=100.0)
    long_profile = [{"steps": [{"temperature_c": 95, "hold_s": 3600}], "repeat_count": 1}]
    await tc.invoke("open_door")
    with pytest.raises(InterlockError, match="lid is open") as refused:
        await tc.precheck("run_profile", {"stages": long_profile})
    assert "close_door" in (refused.value.hint or "")
    await tc.invoke("close_door")
    await tc.precheck("run_profile", {"stages": long_profile})
    run = asyncio.ensure_future(tc.invoke("run_profile", {"stages": long_profile}))

    async def running() -> bool:
        return await tc.read("profile_stage_index") is not None

    await _poll(running)
    for command in ("open_door", "unlock_door"):
        with pytest.raises(InterlockError, match="profile is running") as refused:
            await tc.precheck(command, {})
        assert "stop_profile" in (refused.value.hint or "")
        assert command in (refused.value.hint or "")
    await tc.invoke("stop_profile")
    with pytest.raises(LabmuxError):
        await run
    await tc.precheck("open_door", {})
    await tc.disconnect()


async def test_plate_reader_reads_and_shakes_only_with_the_drawer_in() -> None:
    reader = await _connected(SimPlateReader)
    await reader.invoke("open_door")
    for command, params in (
        ("read_absorbance", {"wavelengths_nm": [450]}),
        ("read_fluorescence", {"excitation_nm": 485, "emission_nm": 535}),
        ("read_luminescence", {}),
        ("start_shaking", {"speed_rpm": 300}),
    ):
        with pytest.raises(InterlockError, match="drawer is open") as refused:
            await reader.precheck(command, params)
        assert "close_door" in (refused.value.hint or "")
    await reader.invoke("close_door")
    await reader.precheck("read_absorbance", {"wavelengths_nm": [450]})
    await reader.disconnect()


async def test_plate_reader_drawer_stays_in_while_a_read_runs() -> None:
    reader = await _connected(SimPlateReader, time_scale=50.0)
    read = asyncio.ensure_future(reader.invoke("read_absorbance", {"wavelengths_nm": [450, 600]}))

    async def reading() -> bool:
        return reader.sim_door_process is not None

    await _poll(reading)
    for command in ("open_door", "unlock_door"):
        with pytest.raises(InterlockError, match="absorbance read") as refused:
            await reader.precheck(command, {})
        assert "cancel_job" in (refused.value.hint or "")  # the reader names what ends the read
    with pytest.raises(InterlockError, match="busy with an absorbance read") as refused:
        await reader.precheck("read_luminescence", {})
    assert "get_job" in (refused.value.hint or "")
    with pytest.raises(InterlockError, match="busy"):
        await reader.precheck("start_shaking", {"speed_rpm": 300})
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert reader.sim_door_process is None
    assert "cancel_job" not in (reader.sim_door_process_hint or "")  # the door's own hint again
    await reader.precheck("open_door", {})
    await reader.disconnect()


async def test_plate_reader_waits_for_the_plate_to_stop_shaking() -> None:
    reader = await _connected(SimPlateReader)
    await reader.invoke("start_shaking", {"speed_rpm": 500})
    for command, params in (("read_absorbance", {"wavelengths_nm": [450]}), ("open_door", {})):
        with pytest.raises(InterlockError, match="shaking") as refused:
            await reader.precheck(command, params)
        assert "stop_shaking" in (refused.value.hint or "")
    await reader.invoke("stop_shaking")
    await reader.precheck("read_absorbance", {"wavelengths_nm": [450]})
    await reader.precheck("open_door", {})
    await reader.disconnect()


async def test_plate_reader_refuses_a_read_without_a_plate() -> None:
    reader = await _connected(SimPlateReader)
    reader.sim_reader_plate_present = False
    with pytest.raises(InterlockError, match="no plate"):
        await reader.precheck("read_absorbance", {"wavelengths_nm": [450]})
    await reader.disconnect()


async def test_syringe_pump_valve_and_plunger_never_move_together() -> None:
    pump = await _connected(SimSyringePump, time_scale=20.0)
    stroke = asyncio.ensure_future(pump.invoke("withdraw", {"volume_ml": 5, "flow_rate_ml_min": 10}))

    async def moving() -> bool:
        return bool(pump.clock.now() < pump.sim_syringe_end_at)

    await _poll(moving)
    with pytest.raises(InterlockError, match="plunger is moving") as refused:
        await pump.precheck("set_valve_position", {"position": "waste"})
    assert "stop_syringe" in (refused.value.hint or "")
    await pump.invoke("stop_syringe")
    with pytest.raises(LabmuxError):
        await stroke
    await pump.precheck("set_valve_position", {"position": "waste"})

    pump.sim_valve_position = None  # an interrupted move: the rotor is between ports
    for command, params in (
        ("withdraw", {"volume_ml": 1, "flow_rate_ml_min": 10}),
        ("home_syringe", {}),
    ):
        with pytest.raises(InterlockError, match="between ports") as refused:
            await pump.precheck(command, params)
        assert "set_valve_position" in (refused.value.hint or "")
    await pump.invoke("set_valve_position", {"position": "waste"})
    await pump.precheck("withdraw", {"volume_ml": 1, "flow_rate_ml_min": 10})
    await pump.precheck("home_syringe", {})
    await pump.disconnect()


async def test_the_lab_refuses_a_run_with_the_lid_open_before_anyone_is_asked(
    ctx: CallContext, approver: Approver
) -> None:
    lab = Lab("t", description="Instrument interlocks through the lab.")
    lab.add_device(SimCentrifuge("cf", options={"time_scale": 1000.0, "seed": 1}))
    async with lab:
        await lab.execute("cf", "open_door", ctx=ctx)
        with pytest.raises(InterlockError) as refused:
            await lab.execute("cf", "spin", {"duration_s": 30, "speed_rpm": 2000}, ctx=ctx)
        assert "close_door" in (refused.value.hint or "")
        assert approver.requests == []
        await lab.execute("cf", "close_door", ctx=ctx)
        job = await lab.execute("cf", "spin", {"duration_s": 30, "speed_rpm": 2000}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED, job.snapshot()
        assert len(approver.requests) == 1


# ---------------------------------------------------------------- configuration


async def test_ports_positions_and_lines_come_from_the_options() -> None:
    valve = SimSelectorValve("v", options={"valve_positions": ["waste", "column_1", "column_2"]})
    position = valve.commands["set_valve_position"].params["properties"]["position"]
    assert position["enum"] == ["waste", "column_1", "column_2"]
    pump = SimSyringePump("p", options={"syringe_volume_ml": 1.0})
    with pytest.raises(InvalidParametersError):
        pump.resolve("withdraw", {"volume_ml": 2, "flow_rate_ml_min": 1})
    arm = SimRobotArm("a", options={"transport_locations": ["a", "b"], "transport_occupied": ["a"]})
    assert arm.commands["move_labware"].params["properties"]["source"]["enum"] == ["a", "b"]
    daq = SimDaq("d")
    channels = {line["channel"] for line in await _read(daq, "io_channels")}
    assert channels == {"ai0", "ai1", "ao0", "di0", "di1", "do0", "do1"}
    assert daq.commands["write_digital_output"].params["properties"]["channel"]["enum"] == ["do0", "do1"]


async def _read(device: SimDevice, name: str) -> Any:
    await device.connect()
    try:
        return await device.read(name)
    finally:
        await device.disconnect()


@pytest.mark.parametrize(
    ("cls", "options"),
    [
        (SimSelectorValve, {"valve_safe_position": "drain"}),
        (SimSelectorValve, {"valve_positions": ["a", "a"]}),
        (SimSyringePump, {"syringe_start_ml": 9.0}),
        (SimThermocycler, {"block_min_c": 50, "block_max_c": 40}),
        (SimThermocycler, {"block_max_c": 110}),  # a block hotter than water boils, under a 110 degC lid
        (SimRobotArm, {"transport_occupied": ["garage"]}),
        (SimPeristalticPump, {"max_flow_rate_ml_min": 500}),
    ],
)
def test_options_that_do_not_describe_the_instrument_are_refused(
    cls: type[SimDevice], options: dict[str, Any]
) -> None:
    with pytest.raises(ConfigurationError):
        cls("x", options=options)


def test_risk_follows_the_instrument() -> None:
    assert SimMassFlowController("m").commands["set_flow_rate"].risk is Risk.MODERATE  # air
    assert SimMassFlowController("m", options={"gas_type": "H2"}).commands["set_flow_rate"].risk is Risk.HIGH
    incubator = SimIncubator("i")
    assert incubator.commands["set_temperature"].risk is Risk.MODERATE
    assert incubator.commands["set_atmosphere"].risk is Risk.MODERATE
    relay = [e for e in SimDaq("d").commands["write_digital_output"].escalations if e.param == "channel"]
    assert [(e.equals, e.risk) for e in relay] == [("do1", Risk.HIGH)]
    hotplate = SimHotplateStirrer("h").commands["set_temperature"].escalations
    assert {e.risk for e in hotplate if e.param == "temperature_c"} == {Risk.MODERATE, Risk.HIGH}
    assert "ramp_rate_c_min" not in SimHeaterShaker("h").commands["set_temperature"].params["properties"]


def test_instruments_that_only_heat_say_so() -> None:
    for cls in (SimHeaterShaker, SimHotplateStirrer, SimPlateReader, SimIncubator):
        assert cls("x").options.temperature_active_cooling is False


async def test_the_incubator_keeps_regulating_when_stopped() -> None:
    incubator = await _connected(SimIncubator)
    await incubator.invoke("set_temperature", {"temperature_c": 37})
    await incubator.invoke("set_atmosphere", {"co2_pct": 5})
    await incubator.stop()
    assert await incubator.read("target_temperature_c") == 37
    assert await incubator.read("target_co2_pct") == 5
    await incubator.disconnect()


async def test_the_ph_meter_and_the_thermometer_agree_on_the_room() -> None:
    meter = await _connected(SimPhMeter)
    thermometer = await _connected(SimThermometer)
    assert await meter.read("temperature_c") == pytest.approx(22.0, abs=0.2)
    assert await thermometer.read("temperature_c") == pytest.approx(22.0, abs=0.2)
    await meter.disconnect()
    await thermometer.disconnect()
    meter = await _connected(SimPhMeter, ambient_c=30.0)
    assert await meter.read("temperature_c") == pytest.approx(30.0, abs=0.2)
    await meter.disconnect()


async def test_the_ph_meter_probe_reads_the_liquid_the_electrode_is_in() -> None:
    meter = await _connected(SimPhMeter)
    meter.sim_ph_temperature_c = 31.0
    assert await meter.read("temperature_c") == pytest.approx(31.0, abs=0.2)
    await meter.disconnect()


async def test_a_calibrated_ph_meter_reads_the_sample_not_the_last_buffer() -> None:
    meter = await _connected(SimPhMeter)
    meter.sim_ph_liquid = 6.2  # the beaker
    await meter.invoke("calibrate_ph", {"buffer_ph": 7.0, "point_index": 1})
    await meter.invoke("calibrate_ph", {"buffer_ph": 4.01, "point_index": 2})
    reading = await meter.invoke("read_ph", {})
    assert reading["calibration_valid"] is True
    assert reading["ph"] == pytest.approx(6.2, abs=0.02)
    await meter.disconnect()
    # Without the option the electrode stays where the mixin leaves it: in the last buffer.
    left = await _connected(SimPhMeter, ph_back_to_sample=False)
    left.sim_ph_liquid = 6.2
    await left.invoke("calibrate_ph", {"buffer_ph": 4.01, "point_index": 1})
    assert (await left.invoke("read_ph", {}))["ph"] == pytest.approx(4.01, abs=0.02)
    await left.disconnect()


async def test_the_ph_meter_puts_the_electrode_back_after_a_failed_point() -> None:
    meter = await _connected(SimPhMeter)
    meter.sim_ph_liquid = 6.2
    meter.sim_ph_slope_pct = 60.0  # a dead electrode: the two-point fit is out of specification
    await meter.invoke("calibrate_ph", {"buffer_ph": 7.0, "point_index": 1})
    with pytest.raises(LabmuxError, match="out of specification"):
        await meter.invoke("calibrate_ph", {"buffer_ph": 4.01, "point_index": 2})
    assert meter.sim_ph_liquid == 6.2
    await meter.disconnect()


async def test_the_thermometer_shows_hundredths_and_refuses_to_read_out_of_range() -> None:
    thermometer = await _connected(SimThermometer)
    for _ in range(5):
        value = await thermometer.read("temperature_c")
        assert value == round(value, 2)
    for true_c, code in ((300.0, "OVERRANGE"), (-80.0, "UNDERRANGE")):
        thermometer.sim_temperature_c = true_c
        thermometer.sim_temperature_at = thermometer.clock.now()
        with pytest.raises(LabmuxError) as refused:
            await thermometer.read("temperature_c")
        assert refused.value.details["device_code"] == code
        assert refused.value.hint
    await thermometer.disconnect()


async def test_the_dispensers_largest_published_volume_is_one_it_dispenses() -> None:
    dispenser = await _connected(SimReagentDispenser)
    top = dispenser.commands["dispense_plate"].params["properties"]["volume_ul"]["maximum"]
    await dispenser.invoke("prime_dispenser", {"volume_ul": 6000, "channel_index": 1})
    await dispenser.invoke("dispense_plate", {"volume_ul": top, "plate_format": 96, "columns": [1]})
    await dispenser.disconnect()


async def test_the_liquid_handler_publishes_only_labware_it_knows() -> None:
    handler = await _connected(SimLiquidHandler)
    known = set(await handler.read("labware_types"))
    allowed = handler.commands["load_labware"].params["properties"]["labware_type"]["enum"]
    assert set(allowed) <= known and "tiprack_96_300ul" in allowed
    await handler.disconnect()


async def test_the_liquid_handler_knows_a_pcr_plate() -> None:
    handler = await _connected(SimLiquidHandler)
    assert "plate_96_pcr_200ul" in await handler.read("labware_types")
    await handler.invoke("load_labware", {"slot": "1", "labware_type": "tiprack_96_300ul"})
    await handler.invoke("load_labware", {"slot": "2", "labware_type": "plate_96_pcr_200ul"})
    move = {"source_slot": "2", "source_wells": ["A1"], "dest_slot": "2", "dest_wells": ["H12"]}
    with pytest.raises(InvalidParametersError, match="200 uL"):
        await handler.invoke("transfer", {**move, "volume_ul": 250})
    await handler.invoke("transfer", {**move, "volume_ul": 20})
    await handler.disconnect()


async def test_transfer_takes_the_smallest_tips_that_hold_the_volume_as_the_description_says() -> None:
    # The description tells a model how tips are chosen; this holds it to that.
    handler = await _connected(SimLiquidHandler)
    assert "smallest tips that hold the volume" in handler.description
    for slot, labware in (("1", "tiprack_96_300ul"), ("2", "tiprack_96_20ul"), ("3", "plate_96_flat_360ul")):
        await handler.invoke("load_labware", {"slot": slot, "labware_type": labware})
    move = {"source_slot": "3", "source_wells": ["A1"], "dest_slot": "3", "dest_wells": ["B1"]}
    await handler.invoke("transfer", {**move, "volume_ul": 5})
    assert set(handler.sim_pipette_tips_used) == {"2"}  # a 20 uL tip, although slot 1 comes first
    await handler.invoke("transfer", {**move, "volume_ul": 50})
    assert handler.sim_pipette_tips_used == {"2": {"A1"}, "1": {"A1"}}  # 50 uL needs a 300 uL tip
    # ... and the way to other tips that the description gives: pick up, transfer with them, drop.
    await handler.invoke("pick_up_tips", {"slot": "1"})
    await handler.invoke("transfer", {**move, "volume_ul": 5, "new_tip": "never"})
    await handler.invoke("drop_tips", {})
    assert handler.sim_pipette_tips_used["1"] == {"A1", "B1"}
    await handler.disconnect()


async def test_the_serial_gadget_talks_only_once_enabled() -> None:
    gadget = SimSerialGadget("g", options={"time_scale": 1000.0})
    assert "send_raw_command" not in gadget.commands
    assert "send_raw_command" in gadget.disabled_commands
    gadget.enable_commands(["send_raw_command"])
    assert gadget.commands["send_raw_command"].risk is Risk.HIGH
    await gadget.connect()
    assert await gadget.invoke("send_raw_command", {"message": "MEAS?"}) == {"response": "23.51"}
    assert (await gadget.invoke("send_raw_command", {"message": "*IDN?"}))["response"]
    await gadget.disconnect()


# ---------------------------------------------------------------- determinism


async def _reader_data(seed: int) -> tuple[Any, Any]:
    reader = SimPlateReader("r", options={"seed": seed, "time_scale": 100_000.0})
    await reader.connect()
    absorbance = await reader.invoke(
        "read_absorbance", {"wavelengths_nm": [450, 600], "wells": ["A1", "B2", "H12"]}
    )
    fluorescence = await reader.invoke(
        "read_fluorescence", {"excitation_nm": 485, "emission_nm": 535, "wells": ["A1", "C3"]}
    )
    await reader.disconnect()
    return absorbance, fluorescence


async def _spectro_data(seed: int) -> Any:
    spectro = SimSpectrophotometer("s", options={"seed": seed, "time_scale": 100_000.0})
    await spectro.connect()
    await spectro.invoke("measure_blank", {})
    data = await spectro.invoke(
        "measure_spectrum", {"start_nm": 250, "end_nm": 300, "step_nm": 10, "cell_index": 2}
    )
    await spectro.disconnect()
    return data


async def test_the_same_seed_gives_the_same_data() -> None:
    first, again, other = await _reader_data(7), await _reader_data(7), await _reader_data(8)
    assert first == again
    assert first != other
    assert await _spectro_data(7) == await _spectro_data(7)


async def test_a_precheck_does_not_change_the_data() -> None:
    asked = SimPlateReader("r", options={"seed": 7, "time_scale": 100_000.0})
    await asked.connect()
    for _ in range(3):  # the lab asks at least twice per command
        await asked.precheck("read_absorbance", {"wavelengths_nm": [450]})
        await asked.precheck("open_door", {})
    data = await asked.invoke("read_absorbance", {"wavelengths_nm": [450, 600], "wells": ["A1", "B2", "H12"]})
    await asked.disconnect()
    assert data == (await _reader_data(7))[0]


class _FrozenClock(SimClock):
    """Simulated time that moves only when a command waits: every device built on it reads alike."""

    def __init__(self, speed: float = 1.0) -> None:
        super().__init__(speed)
        self.t = 0.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        await asyncio.sleep(0)


#: The instruments that add interlocks of their own in ``precheck``.
_PRECHECKING = [cls for _, cls in INSTRUMENTS if "precheck" in vars(cls)]


async def _readings_after(cls: type[SimDevice], prechecks: int) -> tuple[Any, ...]:
    """Every property of a seeded instrument, read after ``prechecks`` rounds of prechecks."""
    device = cls("dev", options={"seed": 5})
    await device.connect()
    if cls is SimPlateReader:
        await device.invoke("start_shaking", {"speed_rpm": 300})  # something for the interlocks to see
    if cls is SimCentrifuge:
        device.sim_door_position = "open"
    for _ in range(prechecks):
        for command, params in EXERCISE[cls].items():
            with contextlib.suppress(LabmuxError):
                await device.precheck(command, params)
    readings = tuple([(name, await device.read(name)) for name in sorted(device.properties)])
    await device.disconnect()
    return readings, device.rng.getstate()


def test_the_instruments_that_precheck_are_known() -> None:
    assert set(_PRECHECKING) == {SimCentrifuge, SimPlateReader, SimThermocycler, SimSyringePump}


@pytest.mark.parametrize("cls", _PRECHECKING, ids=[cls.__name__ for cls in _PRECHECKING])
async def test_any_number_of_prechecks_leaves_the_later_readings_unchanged(
    cls: type[SimDevice], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The lab calls precheck at least twice per command; neither the models nor the seeded noise
    # that every mixin of the device shares may move because of it.
    monkeypatch.setattr("labmux.sim.base.SimClock", _FrozenClock)
    untouched = await _readings_after(cls, 0)
    assert await _readings_after(cls, 1) == untouched
    assert await _readings_after(cls, 7) == untouched


async def test_the_data_has_structure() -> None:
    absorbance, _ = await _reader_data(7)
    by_wavelength: Mapping[float, Mapping[str, float | None]] = {
        r["wavelength_nm"]: r["absorbance_au"] for r in absorbance["readings"]
    }
    # The demo dye absorbs at 450 nm, not at 600: a plausible spectrum, not noise.
    at_450, at_600 = by_wavelength[450.0], by_wavelength[600.0]
    assert at_450["A1"] is not None and at_600["A1"] is not None
    assert at_450["A1"] > at_600["A1"]
