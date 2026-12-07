"""The simulated instruments of the demo laboratory, one class per instrument.

Every class here is a complete instrument put together from the simulated
capability mixins of :mod:`labmux.sim` and :class:`~labmux.sim.base.SimDevice`,
the way a real driver is put together from capabilities and
:class:`~labmux.device.Device`.  They are what ``labmux init`` puts on the
bench, what most front-end tests and examples run against, and the reference
a driver author reads to see how capabilities combine on one device, so each
is written to be read:

* the first paragraph of the class docstring is what a model reads in
  ``describe_device``: what the instrument is, what it holds, and the one or
  two things to know before using it;
* ``Options`` lists the tunables a lab configuration may set, with defaults
  that give the instrument its specification (the mixins read them by name);
* ``limits`` narrow each capability's generous physical bounds to what this
  kind of instrument really does, and ``risks`` / ``escalations`` raise risk
  where the instrument warrants it;
* ``precheck`` holds the interlocks *between* the capabilities of one
  device - a lid that must be shut before a run and stays shut while it
  lasts - which no mixin can know about.  It calls ``super().precheck``
  first, so that every mixin's own interlocks are asked before the
  instrument's.  The lab calls it at least twice per command, so it only
  looks: it asks the mixins' noise-free queries (``sim_door_state()``,
  ``sim_shaking_moving()``, ``rotor_at_rest`` ...), never a property that
  draws measurement noise or moves a model on.  Where two instruments need the same check it is written out
  twice, plainly, because these classes are read as examples.

Where an instrument's vocabulary comes from its options (the ports of a
valve, the lines of a DAQ, the taught positions of an arm) the matching
parameters are narrowed in ``setup`` from the configured names, so that what
is published is what the instrument has.

None of these instruments exists as hardware; the specifications are typical
of the kind, not copied from a product.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field, model_validator

from labmux.capabilities.absorbance_reading import AbsorbanceResult
from labmux.capabilities.fluorescence_reading import FluorescenceResult
from labmux.capabilities.luminescence_reading import LuminescenceResult
from labmux.capabilities.ph_sensing import PhCalibration
from labmux.errors import DeviceError, InterlockError
from labmux.model import Escalation, Risk
from labmux.sim.absorbance_reading import SimAbsorbanceReading
from labmux.sim.atmosphere_control import SimAtmosphereControl
from labmux.sim.barcode_reading import SimBarcodeReading
from labmux.sim.base import SimDevice, SimOptions
from labmux.sim.bulk_dispensing import SimBulkDispensing
from labmux.sim.centrifugation import SimCentrifugation
from labmux.sim.conductivity_sensing import SimConductivitySensing
from labmux.sim.cuvette_spectrophotometry import SimCuvetteSpectrophotometry
from labmux.sim.door_control import SimDoorControl
from labmux.sim.fluorescence_reading import SimFluorescenceReading
from labmux.sim.gas_flow_control import SimGasFlowControl
from labmux.sim.imaging import SimImaging
from labmux.sim.labware_transport import SimLabwareTransport
from labmux.sim.liquid_handling import SimLiquidHandling
from labmux.sim.luminescence_reading import SimLuminescenceReading
from labmux.sim.ph_sensing import SimPhSensing
from labmux.sim.plate_peeling import SimPlatePeeling
from labmux.sim.plate_sealing import SimPlateSealing
from labmux.sim.power_supply import SimPowerSupply
from labmux.sim.pressure import SimPressureControl, SimPressureSensing
from labmux.sim.program_run import SimProgramRun
from labmux.sim.pumping import SimPumping
from labmux.sim.raw_command import SimRawCommand
from labmux.sim.shaking import SimShaking
from labmux.sim.signal_io import SimSignalIo
from labmux.sim.stirring import SimStirring
from labmux.sim.syringe_pumping import SimSyringePumping
from labmux.sim.temperature import SimTemperatureControl, SimTemperatureSensing
from labmux.sim.thermocycling import SimThermocycling
from labmux.sim.valve_switching import SimValveSwitching
from labmux.sim.weighing import SimWeighing

__all__ = [
    "SimBalance",
    "SimBarcodeReader",
    "SimBenchPowerSupply",
    "SimCentrifuge",
    "SimConductivityMeter",
    "SimDaq",
    "SimHeaterShaker",
    "SimHotplateStirrer",
    "SimHplc",
    "SimImager",
    "SimIncubator",
    "SimLiquidHandler",
    "SimMassFlowController",
    "SimPeristalticPump",
    "SimPhMeter",
    "SimPlatePeeler",
    "SimPlateReader",
    "SimPlateSealer",
    "SimPressureGauge",
    "SimReagentDispenser",
    "SimRobotArm",
    "SimSelectorValve",
    "SimSerialGadget",
    "SimSpectrophotometer",
    "SimSyringePump",
    "SimThermocycler",
    "SimThermometer",
    "SimVacuumController",
]

#: Door states in which nothing can get in or out.
_SHUT = ("closed", "locked")


def _check_positions(positions: list[str], safe: str | None) -> None:
    """Shared by the options of the two instruments with a selector valve."""
    if not positions or len(set(positions)) != len(positions) or not all(positions):
        raise ValueError("valve_positions must be distinct, non-empty names")
    if safe is not None and safe not in positions:
        raise ValueError(f"valve_safe_position {safe!r} is not one of valve_positions")


# ---------------------------------------------------------------------------
# heating, shaking, stirring


class HeaterShakerOptions(SimOptions):
    """Options of :class:`SimHeaterShaker`."""

    #: Room temperature (degC): where the plate starts and drifts back to with heating off.
    ambient_c: float = 22.0
    #: It only heats: above its setpoint it cools no faster than the room takes the heat.
    temperature_active_cooling: bool = False
    #: Fastest heating of the plate adapter (degC/min).
    max_ramp_c_min: float = Field(default=8.0, gt=0, le=30)
    #: How quickly the platform reaches its speed and comes to rest (rpm/s).
    shaking_accel_rpm_s: float = Field(default=1500.0, gt=0)


class SimHeaterShaker(SimTemperatureControl, SimShaking, SimDevice):
    """Microplate heater-shaker: holds one SBS-format plate in a clamp, heats it from 30 to 95 degC and
    shakes it orbitally at 200 to 3000 rpm. Lock the clamp (lock_plate) before shaking; it stays locked
    while the platform moves. It heats but cannot cool below room temperature, and the adapter takes
    minutes to reach a setpoint.

    Specification: 30 to 95 degC (no ramp setting), 200 to 3000 rpm orbital.
    Setpoints above 60 degC are raised to moderate risk: the adapter is hot
    enough to scald.  Heating needs no clamp; shaking does (the shaking
    mixin's own interlock), so there is nothing between the two capabilities
    to check here.  ``stop()`` stops the platform and switches heating off.
    """

    driver: ClassVar[str] = "sim.heater_shaker"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated microplate heater-shaker"
    Options: ClassVar[type[BaseModel]] = HeaterShakerOptions
    options: HeaterShakerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "set_temperature": {"temperature_c": {"min": 30, "max": 95}},
        "start_shaking": {"speed_rpm": {"min": 200, "max": 3000}, "duration_s": {"max": 86_400}},
    }
    escalations: ClassVar[Mapping[str, list[Escalation]]] = {
        "set_temperature": [
            Escalation(
                "temperature_c", Risk.MODERATE, above=60, reason="the plate adapter can scald above 60 degC"
            )
        ],
    }
    unsupported_params: ClassVar[Mapping[str, list[str]]] = {"set_temperature": ["ramp_rate_c_min"]}


class HotplateStirrerOptions(SimOptions):
    """Options of :class:`SimHotplateStirrer`."""

    #: Room temperature (degC).
    ambient_c: float = 22.0
    #: It only heats: above its setpoint it cools no faster than the room takes the heat.
    temperature_active_cooling: bool = False
    #: Fastest heating of the top plate (degC/min).
    max_ramp_c_min: float = Field(default=20.0, gt=0, le=60)
    #: How slowly the plate cools once heating is off (s): a ceramic top stays hot a long time.
    cooling_tau_s: float = Field(default=900.0, gt=0)
    #: Magnet speed above which the stir bar breaks away (rpm); depends on bar and liquid.
    stir_bar_decouple_rpm: float = Field(default=1400.0, gt=0)


class SimHotplateStirrer(SimTemperatureControl, SimStirring, SimDevice):
    """Magnetic hotplate stirrer with a ceramic top plate: heats the plate from 30 to 340 degC and turns a
    stir bar at 100 to 1500 rpm. temperature_c is the plate surface, not the liquid on it. The plate stays
    hot for many minutes after heating is switched off; a stir bar can break away at high speed, so ramp
    the speed up.

    Specification: 30 to 340 degC (no ramp setting), 100 to 1500 rpm.
    Setpoints above 60 degC are moderate risk (burns), above 150 degC high
    (vapours of common solvents can ignite on the plate).  Heating and
    stirring are independent, so there is no interlock between them;
    ``stop()`` switches both off, as the stirring capability asks of a
    hotplate stirrer.
    """

    driver: ClassVar[str] = "sim.hotplate_stirrer"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated hotplate stirrer"
    Options: ClassVar[type[BaseModel]] = HotplateStirrerOptions
    options: HotplateStirrerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "set_temperature": {"temperature_c": {"min": 30, "max": 340}},
        "start_stirring": {"speed_rpm": {"min": 100, "max": 1500}},
    }
    escalations: ClassVar[Mapping[str, list[Escalation]]] = {
        "set_temperature": [
            Escalation("temperature_c", Risk.MODERATE, above=60, reason="the top plate burns above 60 degC"),
            Escalation(
                "temperature_c",
                Risk.HIGH,
                above=150,
                reason="solvent vapours can ignite on a plate above 150 degC",
            ),
        ],
    }
    unsupported_params: ClassVar[Mapping[str, list[str]]] = {"set_temperature": ["ramp_rate_c_min"]}


# ---------------------------------------------------------------------------
# centrifuge, balance


class CentrifugeOptions(SimOptions):
    """Options of :class:`SimCentrifuge`."""

    #: Radius of the installed swing-out rotor at the bottom of the buckets (cm); rcf is computed there.
    rotor_radius_cm: float = Field(default=15.5, gt=0, le=30)
    #: Fastest the installed rotor may turn (rpm); a run that needs more is refused.
    max_speed_rpm: float = Field(default=4500.0, gt=0, le=4500)
    #: Run-up and braking at 100 % (rpm/s); a loaded swing-out rotor needs about 15 s each way.
    max_accel_rpm_s: float = Field(default=300.0, gt=0)
    max_brake_rpm_s: float = Field(default=300.0, gt=0)
    #: Time for the motorised lid to open or close (s).
    door_travel_s: float = Field(default=2.0, gt=0)


class SimCentrifuge(SimCentrifugation, SimDoorControl, SimDevice):
    """Refrigerated benchtop centrifuge with a four-place swing-out rotor for tubes and microplates: up to
    4500 rpm (3500 x g), -9 to 40 degC. Close the lid (close_door) before spin; the lid cannot be opened
    or unlocked until the rotor has come to rest. stop_spin only starts braking - wait for rotor_at_rest.
    Load the buckets in balanced pairs: an unbalanced rotor stops the run with an error.

    Specification: 200 to 4500 rpm or 10 to 3500 x g at a 15.5 cm radius,
    up to 99 min at speed.  The lid is the ``door_control`` of the device;
    the interlock holds both ways: no run (and no turning the rotor to a
    bucket) with the lid open, and no opening or unlocking the lid while the
    rotor turns - also while it brakes after ``stop_spin`` or ``stop()``.
    """

    driver: ClassVar[str] = "sim.centrifuge"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated refrigerated benchtop centrifuge"
    Options: ClassVar[type[BaseModel]] = CentrifugeOptions
    options: CentrifugeOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "spin": {
            "duration_s": {"max": 5940},
            "speed_rpm": {"min": 200, "max": 4500},
            "rcf_xg": {"min": 10, "max": 3500},
            "temperature_c": {"min": -9, "max": 40},
        },
        "present_bucket": {"bucket_index": {"max": 4}},
    }

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """The lid interlock: shut before the rotor turns, shut until it has stopped."""
        await super().precheck(command, params)
        if command in ("spin", "present_bucket"):
            lid = self.sim_door_state()
            if lid not in _SHUT:
                raise InterlockError(
                    f"the centrifuge lid is {lid}; the rotor only turns with the lid shut",
                    hint="Call close_door (it returns when the lid is shut), then start again.",
                )
        if command in ("open_door", "unlock_door") and not await self.rotor_at_rest():
            _, until_brake, braking_s = self.sim_rotor_outlook()
            if until_brake is not None:
                hint = (
                    "A run is in progress: wait for it to end, or end it with stop_spin (braking then "
                    f"takes about {max(1.0, braking_s):.0f} s); call {command} again once rotor_at_rest reads true."
                )
            else:
                hint = (
                    f"The rotor is braking: wait until rotor_at_rest reads true (about {max(1.0, braking_s):.0f} s), "
                    f"then call {command} again."
                )
            raise InterlockError(
                "the rotor is still turning; the lid stays shut until it has stopped", hint=hint
            )


class BalanceOptions(SimOptions):
    """Options of :class:`SimBalance`."""

    #: Largest load the balance weighs (g).
    capacity_g: float = Field(default=220.0, gt=0)
    #: Smallest step of the display (g): 0.0001 for an analytical balance.
    readability_g: float = Field(default=0.0001, gt=0)
    #: Time constant of the pan's swing after a load change (s).
    settle_tau_s: float = Field(default=0.4, gt=0)
    #: How long tare and zero wait for a settled reading (s).
    tare_timeout_s: float = Field(default=10.0, gt=0)


class SimBalance(SimWeighing, SimDevice):
    """Analytical balance with a draft shield: 220 g capacity, 0.1 mg readability. Something (a person, a
    robot) puts the vessel on the pan; read_weight waits for a settled reading. Tare with the empty
    container on the pan before adding to it. A load above capacity or a lifted pan is reported as an
    error, never as a number.

    Specification: 220 g x 0.1 mg, settled in a few seconds after a load
    change.  A balance has nothing to stop and one capability, so there is
    no interlock to add.
    """

    driver: ClassVar[str] = "sim.balance"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated analytical balance"
    Options: ClassVar[type[BaseModel]] = BalanceOptions
    options: BalanceOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "read_weight": {"timeout_s": {"max": 120}},
    }


# ---------------------------------------------------------------------------
# liquids

#: Deck slots of the liquid handler.
_DECK_SLOTS = [str(slot) for slot in range(1, 12)]
#: Labware the single-channel 300 uL pipette works with (its 1000 uL tips do not fit it).  The PCR
#: plate is not one of the mixin's built-in types: the mixin reads its format and well volume from
#: the name, as it does for any type a device publishes.
_HANDLER_LABWARE = [
    "plate_384_flat_112ul",
    "plate_96_deepwell_2000ul",
    "plate_96_flat_360ul",
    "plate_96_pcr_200ul",
    "tiprack_96_20ul",
    "tiprack_96_300ul",
    "tuberack_24_1500ul",
]


class LiquidHandlerOptions(SimOptions):
    """Options of :class:`SimLiquidHandler`."""

    #: Default plunger flow rate (uL/s).
    pipette_flow_rate_ul_s: float = Field(default=100.0, gt=0, le=300)
    #: Time for one move of the head across the deck (s).
    pipette_move_s: float = Field(default=1.0, ge=0)
    #: Time to press tips on or eject them (s).
    pipette_tip_s: float = Field(default=2.0, ge=0)


class SimLiquidHandler(SimLiquidHandling, SimDevice):
    """Pipetting robot with an eleven-slot deck (slots '1' to '11') and a single-channel pipette that
    takes 20 and 300 uL tips. Declare what stands in each slot with load_labware (labware_types lists the
    kinds it knows), pick up a tip before aspirate or dispense and drop it afterwards; transfer does all
    of that for each pair of wells. transfer takes fresh tips from the rack with the smallest tips that hold
    the volume (20 uL tips for 20 uL or less): to use other tips, pick_up_tips from their rack and transfer
    with new_tip 'never'.

    Specification: 1 to 300 uL per stroke, up to 300 uL/s, 20 and 300 uL
    tips; ``transfer`` splits larger volumes into strokes.  The tip
    interlocks (no aspirating without tips, no more than the tip holds) are
    the liquid-handling mixin's own; the robot has one capability, so there
    is no interlock between capabilities to add.
    """

    driver: ClassVar[str] = "sim.liquid_handler"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated single-channel pipetting robot"
    Options: ClassVar[type[BaseModel]] = LiquidHandlerOptions
    options: LiquidHandlerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "load_labware": {"slot": {"allowed": _DECK_SLOTS}, "labware_type": {"allowed": _HANDLER_LABWARE}},
        "remove_labware": {"slot": {"allowed": _DECK_SLOTS}},
        "pick_up_tips": {"slot": {"allowed": _DECK_SLOTS}},
        "drop_tips": {"slot": {"allowed": _DECK_SLOTS}},
        "aspirate": {
            "slot": {"allowed": _DECK_SLOTS},
            "volume_ul": {"min": 1, "max": 300},
            "flow_rate_ul_s": {"min": 1, "max": 300},
            "height_from_bottom_mm": {"max": 100},
        },
        "dispense": {
            "slot": {"allowed": _DECK_SLOTS},
            "volume_ul": {"min": 1, "max": 300},
            "flow_rate_ul_s": {"min": 1, "max": 300},
            "height_from_bottom_mm": {"max": 100},
        },
        "transfer": {
            "source_slot": {"allowed": _DECK_SLOTS},
            "dest_slot": {"allowed": _DECK_SLOTS},
            "volume_ul": {"min": 1, "max": 2000},
        },
    }


class ReagentDispenserOptions(SimOptions):
    """Options of :class:`SimReagentDispenser`."""

    #: Liquid volume of one line's tubing (uL): what priming must fill.
    dispenser_tubing_ul: float = Field(default=5000.0, gt=0)
    #: Pump rate while priming and purging (uL/s).
    dispenser_prime_rate_ul_s: float = Field(default=1000.0, gt=0)
    #: Flow out of one nozzle while dispensing (uL/s).
    dispenser_nozzle_rate_ul_s: float = Field(default=250.0, gt=0)


class SimReagentDispenser(SimBulkDispensing, SimDevice):
    """Bulk reagent dispenser with four reagent lines and an eight-nozzle head that fills 96-, 384- or
    1536-well plates column by column, 0.5 to 2000 uL per well (no more than a well of the format holds).
    A line must be primed (prime_dispenser, at least the 5 mL its tubing holds) before it dispenses;
    purge_dispenser pumps the line back into its bottle when done.

    Specification: lines 1 to 4, 0.5 to 2000 uL per well, about 1 mL/s
    priming.  2000 uL is the largest well of any plate it takes (96-well
    deep-well); the mixin refuses more than the largest well of the stated
    format holds, since it cannot tell a deep-well plate from a shallow one.
    Priming and the plate checks are the bulk-dispensing mixin's own; one
    capability, nothing to add between capabilities.
    """

    driver: ClassVar[str] = "sim.reagent_dispenser"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated bulk reagent dispenser"
    Options: ClassVar[type[BaseModel]] = ReagentDispenserOptions
    options: ReagentDispenserOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "dispense_plate": {
            "volume_ul": {"min": 0.5, "max": 2000},
            "plate_format": {"allowed": [96, 384, 1536]},
            "channel_index": {"max": 4},
        },
        "prime_dispenser": {"volume_ul": {"min": 100, "max": 20_000}, "channel_index": {"max": 4}},
        "purge_dispenser": {"channel_index": {"max": 4}},
    }


# ---------------------------------------------------------------------------
# readers

#: The commands of the multimode reader that read the plate.
_READS = ("read_absorbance", "read_fluorescence", "read_luminescence")


class PlateReaderOptions(SimOptions):
    """Options of :class:`SimPlateReader`."""

    #: Plate format the reader is set up for (used when a read does not say).
    plate_format: Literal[96, 384] = 96
    #: Room temperature (degC).
    ambient_c: float = 22.0
    #: It only heats: above its setpoint it cools no faster than the room takes the heat.
    temperature_active_cooling: bool = False
    #: Fastest heating of the reading chamber (degC/min): incubation is slow.
    max_ramp_c_min: float = Field(default=2.0, gt=0, le=10)
    #: Time for the drawer to move out or in (s).
    door_travel_s: float = Field(default=1.5, gt=0)


class SimPlateReader(
    SimAbsorbanceReading,
    SimFluorescenceReading,
    SimLuminescenceReading,
    SimShaking,
    SimTemperatureControl,
    SimDoorControl,
    SimDevice,
):
    """Multimode microplate reader for 96- and 384-well plates: absorbance (230-1000 nm), fluorescence
    intensity and luminescence, with an orbital shaker, incubation from 26 to 45 degC and a motorised
    plate drawer. Load the plate with open_door, then close_door: nothing is read or shaken with the
    drawer out, the drawer stays in while a read runs or the plate shakes, and reads wait until shaking
    has stopped. Values are raw: no blank is subtracted.

    Specification: absorbance 230 to 1000 nm; fluorescence excitation 230 to
    850 nm and emission 280 to 850 nm, gain 0 to 255; luminescence 0.01 to
    20 s per well; shaking 100 to 1000 rpm; incubation 26 to 45 degC.  The
    plate drawer is the ``door_control`` of the device.  A read is "the
    process behind the door" (``sim_door_process``) while it runs, so the
    door mixin itself refuses to open the drawer; this class refuses reads
    and shaking with the drawer out, a second read during one, and reading
    while the plate shakes.
    """

    driver: ClassVar[str] = "sim.plate_reader"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated multimode microplate reader"
    Options: ClassVar[type[BaseModel]] = PlateReaderOptions
    options: PlateReaderOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "read_absorbance": {
            "wavelengths_nm": {"min": 230, "max": 1000},
            "plate_format": {"allowed": [96, 384]},
            "flash_count": {"max": 100},
            "settle_time_s": {"max": 5},
        },
        "read_fluorescence": {
            "excitation_nm": {"min": 230, "max": 850},
            "emission_nm": {"min": 280, "max": 850},
            "plate_format": {"allowed": [96, 384]},
            "gain": {"max": 255},
            "focal_height_mm": {"max": 25},
            "flash_count": {"max": 100},
        },
        "read_luminescence": {
            "integration_time_s": {"min": 0.01, "max": 20},
            "plate_format": {"allowed": [96, 384]},
            "focal_height_mm": {"max": 25},
        },
        "start_shaking": {"speed_rpm": {"min": 100, "max": 1000}, "duration_s": {"max": 3600}},
        "set_temperature": {"temperature_c": {"min": 26, "max": 45}},
    }
    unsupported_params: ClassVar[Mapping[str, list[str]]] = {"set_temperature": ["ramp_rate_c_min"]}

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Drawer in before reading or shaking; one thing at a time on the plate."""
        await super().precheck(command, params)
        if command in (*_READS, "start_shaking"):
            drawer = self.sim_door_state()
            if drawer not in _SHUT:
                raise InterlockError(
                    f"the plate drawer is {drawer}; the reader reads and shakes only with the drawer in",
                    hint="Call close_door (it returns when the drawer is in), then try again.",
                )
            if self.sim_door_process is not None:
                raise InterlockError(
                    f"the reader is busy with {self.sim_door_process}",
                    hint="Wait for that read's job to finish (get_job), then try again.",
                )
        if command in _READS and self.sim_shaking_moving():
            raise InterlockError(
                "the plate is still shaking; the reader reads a plate at rest",
                hint="Call stop_shaking (it returns when the plate is at rest), then read.",
            )
        if command == "open_door" and self.sim_shaking_moving():
            raise InterlockError(
                "the plate is shaking; the drawer stays in until it is at rest",
                hint="Call stop_shaking (it returns when the plate is at rest), then open_door.",
            )

    @contextlib.contextmanager
    def _drawer_held(self, what: str) -> Iterator[None]:
        """Mark ``what`` as the process behind the drawer while it runs, for the door's own interlock."""
        hint = self.sim_door_process_hint
        self.sim_door_process = what
        self.sim_door_process_hint = (
            f"Wait for {what} to finish (see its job with get_job), or end it with cancel_job; "
            "then open the drawer."
        )
        try:
            yield
        finally:
            if self.sim_door_process == what:
                self.sim_door_process = None
                self.sim_door_process_hint = hint

    # The reads are wrapped only to mark what runs behind the drawer, for the door's own interlock.

    async def read_absorbance(
        self,
        wavelengths_nm: list[float],
        plate_format: int | None = None,
        wells: list[str] | None = None,
        flash_count: int | None = None,
        settle_time_s: float | None = None,
    ) -> AbsorbanceResult:
        """Read absorbance with the drawer held in."""
        with self._drawer_held("an absorbance read"):
            return await super().read_absorbance(
                wavelengths_nm, plate_format, wells, flash_count, settle_time_s
            )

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
        """Read fluorescence with the drawer held in."""
        with self._drawer_held("a fluorescence read"):
            return await super().read_fluorescence(
                excitation_nm, emission_nm, plate_format, wells, gain, optics, focal_height_mm, flash_count
            )

    async def read_luminescence(
        self,
        integration_time_s: float = 1.0,
        plate_format: int | None = None,
        wells: list[str] | None = None,
        focal_height_mm: float | None = None,
    ) -> LuminescenceResult:
        """Read luminescence with the drawer held in."""
        with self._drawer_held("a luminescence read"):
            return await super().read_luminescence(integration_time_s, plate_format, wells, focal_height_mm)


class SpectrophotometerOptions(SimOptions):
    """Options of :class:`SimSpectrophotometer`."""

    #: Light the lamps when the device is created (they then warm up) instead of long before.
    cuvette_cold_start: bool = False
    #: Warm-up time of the deuterium lamp (s).
    cuvette_lamp_warmup_s: float = Field(default=900.0, ge=0)
    #: Path length of the cuvettes in the changer (mm).
    cuvette_path_length_mm: float = Field(default=10.0, gt=0, le=100)


class SimSpectrophotometer(SimCuvetteSpectrophotometry, SimDevice):
    """Double-beam UV-Vis spectrophotometer, 190 to 1100 nm, with an eight-position cell changer for 10 mm
    cuvettes. Measure a blank first (measure_blank, solvent in cell 1): without a current blank, values
    include the cuvette and solvent and blank_valid is false. After a cold start the lamps need 15 minutes
    before anything is measured (lamp_ready).

    Specification: 190 to 1100 nm, steps of 0.1 to 10 nm, photometric range
    4 AU, cells 1 to 8.  The lamp interlock is the mixin's own; there is no
    sample compartment door to watch and one capability, so nothing to add.
    """

    driver: ClassVar[str] = "sim.spectrophotometer"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated double-beam UV-Vis spectrophotometer"
    Options: ClassVar[type[BaseModel]] = SpectrophotometerOptions
    options: SpectrophotometerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "measure_blank": {"cell_index": {"max": 8}},
        "measure_absorbance": {"wavelengths_nm": {"min": 190, "max": 1100}, "cell_index": {"max": 8}},
        "measure_spectrum": {
            "start_nm": {"min": 190, "max": 1100},
            "end_nm": {"min": 190, "max": 1100},
            "step_nm": {"min": 0.1, "max": 10},
            "cell_index": {"max": 8},
        },
    }


class ImagerOptions(SimOptions):
    """Options of :class:`SimImager`."""

    #: Format of the plate on the stage.
    plate_format: Literal[6, 12, 24, 48, 96, 384] = 96
    #: Stage speed between wells (mm/s).
    imaging_stage_mm_s: float = Field(default=25.0, gt=0)
    #: Time for one autofocus sweep (s).
    imaging_autofocus_s: float = Field(default=1.5, ge=0)


class SimImager(SimImaging, SimDevice):
    """Inverted plate imager (widefield microscope) with brightfield and three fluorescence channels
    (dapi, gfp, rfp), four objectives (4x, 10x, 20x, 40x) and a 2048 x 1536 camera; it images one well of
    the plate on its stage at a time. Use autofocus unless the focus height is known: the plate bottom is
    not perfectly flat. Images are stored on the instrument and returned as URIs.

    Specification: exposure 0.1 ms to 10 s, gain 1 to 24, focus drive 0 to
    25 mm (front lens height; the plate bottom sits just above it, so no
    position in range touches the plate).  The illumination is LEDs inside
    a closed housing, so ``capture_image`` keeps the capability's risk.
    """

    driver: ClassVar[str] = "sim.imager"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated plate imager"
    Options: ClassVar[type[BaseModel]] = ImagerOptions
    options: ImagerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "capture_image": {
            "exposure_s": {"min": 0.0001, "max": 10},
            "gain": {"min": 1, "max": 24},
            "optical_channel": {"allowed": ["brightfield", "dapi", "gfp", "rfp"]},
            "objective": {"allowed": ["4x", "10x", "20x", "40x"]},
            "focus_z_mm": {"min": 0, "max": 25},
        },
    }


# ---------------------------------------------------------------------------
# thermal cycler, incubator


class ThermocyclerOptions(SimOptions):
    """Options of :class:`SimThermocycler`."""

    #: Lowest and highest block temperature (degC); a profile with a step outside is refused.  No
    #: block goes above 100 degC: the heated lid (at most 110) must stay hotter than the samples.
    block_min_c: float = Field(default=4.0, ge=0)
    block_max_c: float = Field(default=99.0, le=100)
    #: Fastest block ramp (degC/s).
    block_max_ramp_c_s: float = Field(default=4.0, gt=0, le=10)
    #: Lid temperature when a profile does not give one (degC).
    lid_default_c: float = Field(default=105.0, ge=30, le=110)
    #: Time for the motorised lid to open or close (s).
    door_travel_s: float = Field(default=4.0, gt=0)

    @model_validator(mode="after")
    def _block_range(self) -> ThermocyclerOptions:
        if self.block_min_c >= self.block_max_c:
            raise ValueError("block_min_c must be below block_max_c")
        return self


class SimThermocycler(SimThermocycling, SimTemperatureSensing, SimDoorControl, SimDevice):
    """96-well thermal cycler (PCR machine) with a motorised heated lid: block 4 to 99 degC at up to 4
    degC/s, lid 30 to 110 degC, 5 to 100 uL per well. Close the lid (close_door) before run_profile; it
    stays shut until the profile has ended or been aborted with stop_profile. Block and lid heating switch
    off when a profile ends, so samples drift to room temperature: temperature_c (the block) and
    lid_temperature_c show how far.

    Specification: block 4 to 99 degC (every step of a profile is checked
    before it starts), lid 30 to 110 degC (105 by default).  The lid is the
    ``door_control`` of the device: ``precheck`` refuses a profile with the
    lid open, and opening or unlocking the lid while a profile runs.
    """

    driver: ClassVar[str] = "sim.thermocycler"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated 96-well thermal cycler"
    Options: ClassVar[type[BaseModel]] = ThermocyclerOptions
    options: ThermocyclerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "run_profile": {
            "lid_temperature_c": {"min": 30, "max": 110},
            "sample_volume_ul": {"min": 5, "max": 100},
        },
    }

    async def temperature_c(self) -> float:
        """The block's temperature, read by the block's own sensor."""
        self.sim_temperature_c = self.sim_block_temperature_c()
        self.sim_temperature_at = self.clock.now()
        return await super().temperature_c()

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """The lid interlock: shut before a profile, shut while it runs."""
        await super().precheck(command, params)
        if command == "run_profile":
            lid = self.sim_door_state()
            if lid not in _SHUT:
                raise InterlockError(
                    f"the lid is {lid}; a profile runs only with the heated lid shut on the plate",
                    hint="Call close_door (it returns when the lid is shut), then run_profile.",
                )
        if command in ("open_door", "unlock_door") and await self.profile_stage_index() is not None:
            raise InterlockError(
                "a profile is running; the lid stays shut until it has ended",
                hint=f"Wait for run_profile to return, or abort the run with stop_profile, then {command}.",
            )


class IncubatorOptions(SimOptions):
    """Options of :class:`SimIncubator`."""

    #: Room temperature (degC).
    ambient_c: float = 22.0
    #: It only heats: above its setpoint it cools no faster than the room takes the heat.
    temperature_active_cooling: bool = False
    #: Fastest heating of the chamber (degC/min): a water-jacketed chamber is slow.
    max_ramp_c_min: float = Field(default=1.0, gt=0, le=5)
    #: Time constant of the chamber settling on its setpoint (s).
    temperature_tau_s: float = Field(default=300.0, gt=0)
    #: Keep the temperature setpoint on stop(): the safe state of an incubator with cultures.
    temperature_hold_on_stop: bool = True
    #: Keep regulating CO2, oxygen and humidity on stop(), for the same reason.
    atmosphere_hold_on_stop: bool = True
    #: Highest oxygen setpoint (%): the chamber has nitrogen to lower oxygen, no oxygen supply.
    o2_max_pct: float = Field(default=21.0, ge=1, le=21)
    #: Setpoints it is already holding when the lab starts, reached long ago - an incubator with
    #: cultures inside runs day and night (degC, % CO2).  None: switched off, at room conditions.
    initial_temperature_c: float | None = Field(default=None, ge=25, le=50)
    initial_co2_pct: float | None = Field(default=None, ge=0, le=20)


class SimIncubator(SimTemperatureControl, SimAtmosphereControl, SimDoorControl, SimDevice):
    """CO2 incubator for cell culture: chamber 25 to 50 degC, CO2 0 to 20 %, oxygen 1 to 21 % (lowered
    with nitrogen), humidity up to 95 %; 37 degC and 5 % CO2 is the usual setting, reached over tens of
    minutes. It keeps regulating when stopped, even on an emergency stop, because the cultures inside die
    without it. Changing a setpoint is moderate risk. In this simulation opening the door does not
    disturb the chamber's atmosphere. With the options initial_temperature_c and initial_co2_pct it is
    already holding those setpoints when the lab starts; without them it starts switched off.

    Specification: as above; setpoints are approached over minutes (CO2) to
    tens of minutes (temperature, humidity).  The door may be opened at any
    time - nothing inside moves or is hazardous - so there is no interlock
    between the door and regulation.  A real chamber loses CO2 and humidity
    through an open door; no mixin models that, and the description says so
    rather than promise it.  ``stop_temperature_control`` and
    ``stop_atmosphere_control`` do switch regulation off when asked for.
    """

    driver: ClassVar[str] = "sim.incubator"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated CO2 incubator"
    Options: ClassVar[type[BaseModel]] = IncubatorOptions
    options: IncubatorOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "set_temperature": {"temperature_c": {"min": 25, "max": 50}},
        "set_atmosphere": {
            "co2_pct": {"min": 0, "max": 20},
            "o2_pct": {"min": 1, "max": 21},
            "humidity_pct": {"min": 0, "max": 95},
        },
    }
    risks: ClassVar[Mapping[str, Risk | str]] = {
        "set_temperature": Risk.MODERATE,
        "set_atmosphere": Risk.MODERATE,
    }
    unsupported_params: ClassVar[Mapping[str, list[str]]] = {"set_temperature": ["ramp_rate_c_min"]}

    def sim_init(self) -> None:
        # Runs after the mixins' own sim_init: start on the setpoints the options give, already there.
        now = self.clock.now()
        if self.options.initial_temperature_c is not None:
            self.sim_target_temperature_c = self.options.initial_temperature_c
            self.sim_temperature_c = self.options.initial_temperature_c
            self.sim_temperature_at = now
        if self.options.initial_co2_pct is not None:
            self.sim_target_co2_pct = self.options.initial_co2_pct
            self.sim_co2_pct = self.options.initial_co2_pct
            self.sim_atmosphere_at = now


# ---------------------------------------------------------------------------
# pumps and valves


class SyringePumpOptions(SimOptions):
    """Options of :class:`SimSyringePump`."""

    #: Capacity of the installed syringe (mL); strokes are narrowed to it.
    syringe_volume_ml: float = Field(default=5.0, gt=0, le=50)
    #: Fill level at power-up (mL); None when the pump must be homed before it knows it.
    syringe_start_ml: float | None = Field(default=0.0, ge=0)
    #: Fastest plunger speed with this syringe (mL/min).
    syringe_max_flow_ml_min: float = Field(default=50.0, gt=0, le=500)
    #: Names of the valve's ports, in order round the valve; say where each one goes.
    valve_positions: list[str] = Field(
        default_factory=lambda: ["reservoir", "waste", "line_1", "line_2", "line_3", "line_4"]
    )
    #: Port the valve turns to on stop(); None leaves it where it is.
    valve_safe_position: str | None = None

    @model_validator(mode="after")
    def _fits(self) -> SyringePumpOptions:
        if self.syringe_start_ml is not None and self.syringe_start_ml > self.syringe_volume_ml:
            raise ValueError("syringe_start_ml is more than the syringe holds")
        _check_positions(self.valve_positions, self.valve_safe_position)
        return self


class SimSyringePump(SimSyringePumping, SimValveSwitching, SimDevice):
    """Syringe pump with a six-port distribution valve: the syringe (5 mL unless configured) draws from
    one port and pushes to another. Turn the valve to a port with set_valve_position, then withdraw or
    infuse; the valve does not turn while the plunger moves, and the plunger does not move while the valve
    is between ports. home_syringe empties the syringe through the selected port.

    Specification: strokes up to the syringe's capacity at up to 50 mL/min
    (both from the options, narrowed in ``setup``); ports named in the
    options, by default reservoir, waste and line_1 to line_4.  ``precheck``
    holds the interlock between the two capabilities, both ways, because
    turning the valve under a moving plunger pushes liquid into a closed
    port or draws air.
    """

    driver: ClassVar[str] = "sim.syringe_pump"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated syringe pump with distribution valve"
    Options: ClassVar[type[BaseModel]] = SyringePumpOptions
    options: SyringePumpOptions

    def setup(self) -> None:
        super().setup()
        # Narrowed from the options: the syringe and the port names are this pump's configuration.
        stroke = {
            "volume_ml": {"max": self.options.syringe_volume_ml},
            "flow_rate_ml_min": {"max": self.options.syringe_max_flow_ml_min},
        }
        self.apply_overrides(
            limits={
                "withdraw": stroke,
                "infuse": stroke,
                "set_valve_position": {"position": {"allowed": list(self.options.valve_positions)}},
            },
            source=f"driver {self.driver_name!r}",
        )

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Plunger and valve never move together."""
        await super().precheck(command, params)
        if command in ("withdraw", "infuse", "home_syringe") and await self.valve_position() is None:
            raise InterlockError(
                "the valve is between ports (turning, or stopped part-way)",
                hint="Call set_valve_position to put it on a port (it returns when seated), "
                "then move the plunger.",
            )
        if command == "set_valve_position" and self.sim_syringe_moving():
            raise InterlockError(
                "the plunger is moving; the valve turns only with the plunger at rest",
                hint="Wait for the stroke to return, or halt it with stop_syringe, then set_valve_position.",
            )


class PeristalticPumpOptions(SimOptions):
    """Options of :class:`SimPeristalticPump`."""

    #: Fastest flow of the head with the installed tubing (mL/min); faster requests are refused.
    max_flow_rate_ml_min: float = Field(default=100.0, gt=0, le=100)


class SimPeristalticPump(SimPumping, SimDevice):
    """Peristaltic pump with a reversible head and 3.2 mm bore tubing: 0.1 to 100 mL/min, forward or
    reverse. start_pumping with a volume or a duration returns when that is done; without either it runs
    until stop_pumping. The rollers pinch the tubing shut, so nothing flows through a stopped pump.

    Specification: 0.1 to 100 mL/min, up to 10 L per run.  The bore matters:
    a 3.2 mm tube moves about 0.25 mL per turn of the head, so 100 mL/min is
    a fast but ordinary 400 rpm; with 1.6 mm tubing it would take 1500 rpm.
    One capability, no interlock to add.
    """

    driver: ClassVar[str] = "sim.peristaltic_pump"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated peristaltic pump"
    Options: ClassVar[type[BaseModel]] = PeristalticPumpOptions
    options: PeristalticPumpOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "start_pumping": {"flow_rate_ml_min": {"min": 0.1, "max": 100}, "volume_ml": {"max": 10_000}},
    }


class SelectorValveOptions(SimOptions):
    """Options of :class:`SimSelectorValve`."""

    #: Names of the six ports, in order round the valve; say where each one goes.
    valve_positions: list[str] = Field(
        default_factory=lambda: ["waste", "sample", "reagent_a", "reagent_b", "buffer", "column"],
        min_length=2,
        max_length=6,
    )
    #: Port the valve turns to on stop(); None leaves it where it is.
    valve_safe_position: str | None = None
    #: Time to pass one port (s).
    valve_port_s: float = Field(default=0.15, gt=0)

    @model_validator(mode="after")
    def _names(self) -> SelectorValveOptions:
        _check_positions(self.valve_positions, self.valve_safe_position)
        return self


class SimSelectorValve(SimValveSwitching, SimDevice):
    """Six-port rotary selector valve that connects one common line to one of six named ports (by default
    waste, sample, reagent_a, reagent_b, buffer, column). set_valve_position returns when the rotor is
    seated, within about half a second; valve_position is null while it turns and after a move that was
    stopped part-way.

    Specification: six ports, about 0.15 s per port passed.  The positions
    come from the options, so ``position`` is narrowed to them in ``setup``.
    """

    driver: ClassVar[str] = "sim.selector_valve"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated six-port selector valve"
    Options: ClassVar[type[BaseModel]] = SelectorValveOptions
    options: SelectorValveOptions

    def setup(self) -> None:
        super().setup()
        self.apply_overrides(
            limits={"set_valve_position": {"position": {"allowed": list(self.options.valve_positions)}}},
            source=f"driver {self.driver_name!r}",
        )


# ---------------------------------------------------------------------------
# meters and sensors


class PhMeterOptions(SimOptions):
    """Options of :class:`SimPhMeter`."""

    #: Room temperature (degC): the liquid the electrode is in starts at it.
    ambient_c: float = 22.0
    #: Time constant of the electrode (s): a few seconds for a fresh one, longer as it ages.
    ph_response_tau_s: float = Field(default=6.0, gt=0)
    #: The electrode's true slope (% of ideal) and offset (mV), which calibration finds.
    ph_electrode_slope_pct: float = Field(default=97.0, gt=0)
    ph_electrode_offset_mv: float = 8.0
    #: After each calibration point the person rinses the electrode and puts it back into the liquid
    #: it came from, as the usual procedure has it; False leaves it standing in the buffer.
    ph_back_to_sample: bool = True


class SimPhMeter(SimPhSensing, SimTemperatureSensing, SimDevice):
    """Benchtop pH meter with a combination glass electrode and a temperature probe in the same liquid: pH
    0 to 14 with automatic temperature compensation. Calibrate before measurements that matter: one buffer
    sets the offset, two or three also the slope; each calibration point asks a person to put the
    electrode into the stated buffer, and back into the sample afterwards. read_ph waits for a stable
    reading.

    Specification: pH 0 to 14, 0.002 pH noise, buffers 1.68, 4.01, 6.86,
    7.00, 9.18, 10.01 and 12.45, up to three calibration points.  The
    temperature probe sits next to the electrode, so ``temperature_c`` reads
    the liquid the electrode is in (``sim_ph_temperature_c``); a person, not
    the meter, moves the probe, so there is no interlock to add.  The mixin
    leaves the electrode in the last buffer; this meter puts it back where
    it was (``ph_back_to_sample``), so that a reading after a calibration is
    of the sample, which is what anyone reading it expects.
    """

    driver: ClassVar[str] = "sim.ph_meter"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated benchtop pH meter"
    Options: ClassVar[type[BaseModel]] = PhMeterOptions
    options: PhMeterOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "calibrate_ph": {
            "buffer_ph": {"allowed": [1.68, 4.01, 6.86, 7.0, 9.18, 10.01, 12.45]},
            "point_index": {"max": 3},
        },
    }

    async def temperature_c(self) -> float:
        """Temperature of the liquid the electrode is in, read by the probe beside it."""
        # One liquid, two sensors: the probe follows whatever the electrode is put into.
        self.sim_temperature_c = self.sim_ph_temperature_c
        self.sim_temperature_at = self.clock.now()
        return await super().temperature_c()

    async def calibrate_ph(self, buffer_ph: float, point_index: int = 1) -> PhCalibration:
        """Take one calibration point; the electrode then goes back into the sample."""
        sample = self.sim_ph_liquid
        try:
            return await super().calibrate_ph(buffer_ph, point_index)
        finally:
            # Also after a failed or stopped point: nobody leaves an electrode standing in a buffer.
            if self.options.ph_back_to_sample and self.sim_ph_liquid != sample:
                self.sim_ph_liquid = sample


class ConductivityMeterOptions(SimOptions):
    """Options of :class:`SimConductivityMeter`."""

    #: Time constant of the probe (s).
    conductivity_response_tau_s: float = Field(default=4.0, gt=0)
    #: The probe's true cell constant (1/cm), which calibration finds.
    conductivity_probe_constant_per_cm: float = Field(default=1.03, gt=0)


class SimConductivityMeter(SimConductivitySensing, SimDevice):
    """Benchtop conductivity meter with a two-electrode cell (cell constant about 1 /cm) and temperature
    compensation to 25 degC. Calibrate with a KCl standard (0.0845, 1.413, 12.88 or 111.8 mS/cm): the
    person approving puts the probe into it. Until then readings use the nominal cell constant and are
    reported as uncalibrated. read_conductivity waits for a stable reading.

    Specification: 0 to 500 mS/cm, 0.1 % noise, calibration valid 30 days.
    One capability, no interlock to add.
    """

    driver: ClassVar[str] = "sim.conductivity_meter"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated benchtop conductivity meter"
    Options: ClassVar[type[BaseModel]] = ConductivityMeterOptions
    options: ConductivityMeterOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "calibrate_conductivity": {"standard_ms_cm": {"allowed": [0.0845, 1.413, 12.88, 111.8]}},
    }


class ThermometerOptions(SimOptions):
    """Options of :class:`SimThermometer`."""

    #: Temperature of the medium the probe is in when nothing is changed (degC).
    ambient_c: float = 22.0
    #: Time constant of the probe's medium drifting back to ambient (s).
    cooling_tau_s: float = Field(default=600.0, gt=0)
    #: Standard deviation of a reading (degC).
    temperature_noise_c: float = Field(default=0.02, ge=0)


class SimThermometer(SimTemperatureSensing, SimDevice):
    """Platinum resistance (Pt100) thermometer: a probe with a reader, -50 to 250 degC, 0.01 degC
    resolution. It reads whatever the probe is in - room air unless someone has put it into something. It
    only reads; a temperature outside its range is reported as an error, not as a number.

    Specification: -50 to 250 degC, shown to 0.01 degC, 0.02 degC noise.
    Nothing to command, so no limits and no interlocks; the reading is
    rounded and range-checked here, as the reader's display would.
    """

    driver: ClassVar[str] = "sim.thermometer"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated Pt100 thermometer"
    Options: ClassVar[type[BaseModel]] = ThermometerOptions
    options: ThermometerOptions

    #: Measuring range of the probe and reader (degC).
    RANGE_C: ClassVar[tuple[float, float]] = (-50.0, 250.0)

    async def temperature_c(self) -> float:
        """The probe's temperature as the reader shows it: to 0.01 degC, and only within its range."""
        value = await super().temperature_c()
        low, high = self.RANGE_C
        if not low <= value <= high:
            raise DeviceError(
                f"the probe reads {'above' if value > high else 'below'} the thermometer's range "
                f"({low:g} to {high:g} degC)",
                device_code="OVERRANGE" if value > high else "UNDERRANGE",
                hint="Take the probe out of whatever it is in, or measure with a thermometer for that range.",
            )
        return round(value, 2)


class PressureGaugeOptions(SimOptions):
    """Options of :class:`SimPressureGauge`."""

    #: Atmospheric pressure (absolute mbar): what the closed volume holds until something changes it.
    ambient_mbar: float = Field(default=1013.25, gt=0)
    #: Measuring range of the gauge (absolute mbar); outside it a reading is an error.
    sensor_min_mbar: float = Field(default=1.0, gt=0)
    sensor_max_mbar: float = Field(default=2000.0, gt=0)


class SimPressureGauge(SimPressureSensing, SimDevice):
    """Capacitance (diaphragm) pressure gauge on a closed volume, absolute, 1 to 2000 mbar. It only reads;
    a pressure outside its range is reported as an error (overrange or underrange), not as a number.

    Specification: 1 to 2000 mbar absolute, 0.02 mbar plus 0.01 % of the
    reading.  Nothing to command, so no limits and no interlocks.
    """

    driver: ClassVar[str] = "sim.pressure_gauge"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated capacitance pressure gauge"
    Options: ClassVar[type[BaseModel]] = PressureGaugeOptions
    options: PressureGaugeOptions


class BarcodeReaderOptions(SimOptions):
    """Options of :class:`SimBarcodeReader`."""

    #: Typical duration of one scan attempt (s).
    barcode_decode_s: float = Field(default=0.2, gt=0)


class SimBarcodeReader(SimBarcodeReading, SimDevice):
    """Fixed-mount 1D/2D barcode reader aimed at one plate position. read_barcode returns the code in
    front of its window, and fails with a timeout when there is none (an empty position or an unreadable
    label) - it never returns an old code.

    Specification: Code 128, Code 39, EAN-13, Data Matrix and QR, a few
    scan attempts per second.  No moving parts, no interlocks.
    """

    driver: ClassVar[str] = "sim.barcode_reader"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated fixed-mount barcode reader"
    Options: ClassVar[type[BaseModel]] = BarcodeReaderOptions
    options: BarcodeReaderOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "read_barcode": {"timeout_s": {"max": 30}},
    }


# ---------------------------------------------------------------------------
# power, gas, vacuum


class PowerSupplyOptions(SimOptions):
    """Options of :class:`SimPowerSupply`."""

    #: Resistance of what is wired to the terminals (ohm); None for open terminals.
    load_resistance_ohm: float | None = Field(default=100.0, gt=0)
    #: Time constant of the output capacitors discharging after the output is switched off (s).
    discharge_time_constant_s: float = Field(default=2.0, gt=0)


class SimBenchPowerSupply(SimPowerSupply, SimDevice):
    """Single-output DC bench power supply, 0 to 30 V and 0 to 5 A, with a load wired to its terminals; it
    works in constant voltage or, when the load would draw more than the current limit, constant current
    (output_mode). Give the setpoints with set_output, then enable_output; after a reconnect set_output
    must be given again first. disable_output switches the output off; the terminals discharge over a few
    seconds.

    Specification: 0 to 30 V, 0 to 5 A, unipolar.  The interlock on
    ``enable_output`` (setpoints given since connecting) is the mixin's own;
    one capability, nothing to add.
    """

    driver: ClassVar[str] = "sim.power_supply"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated 30 V / 5 A bench power supply"
    Options: ClassVar[type[BaseModel]] = PowerSupplyOptions
    options: PowerSupplyOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "set_output": {"voltage_v": {"min": 0, "max": 30}, "current_limit_a": {"min": 0, "max": 5}},
    }


#: Gases a mass flow controller may meter without a high-risk setpoint: everything else is toxic,
#: flammable, oxidising or (in a closed room) an asphyxiant.
_HARMLESS_GASES = ("air",)


class MassFlowControllerOptions(SimOptions):
    """Options of :class:`SimMassFlowController`."""

    #: Full scale of the controller (sccm); setpoints are narrowed to it.
    full_scale_sccm: float = Field(default=1000.0, gt=0, le=1000)
    #: The gas the controller is calibrated for; anything but air makes set_flow_rate high risk.
    gas_type: Literal["air", "N2", "Ar", "He", "CO2", "O2", "H2", "CH4"] = "air"
    #: Time constant of the flow settling on a new setpoint (s).
    flow_time_constant_s: float = Field(default=0.7, gt=0)


class SimMassFlowController(SimGasFlowControl, SimDevice):
    """Thermal mass flow controller, 0 to 1000 sccm, calibrated for one gas (gas_type; air unless
    configured). set_flow_rate changes the setpoint and the flow settles within about three seconds;
    flow_rate_sccm is the measured flow, and a flow that stays near zero means the gas supply is shut or
    empty. stop_flow closes the control valve.

    Specification: 0 to 1000 sccm (or the configured full scale, narrowed in
    ``setup``), 0.1 % of full scale noise.  ``set_flow_rate`` is high risk
    for every gas but air, as the capability asks for toxic, flammable,
    oxidising and asphyxiant gases; the risk follows the configured gas.
    """

    driver: ClassVar[str] = "sim.mass_flow_controller"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated thermal mass flow controller"
    Options: ClassVar[type[BaseModel]] = MassFlowControllerOptions
    options: MassFlowControllerOptions

    def setup(self) -> None:
        super().setup()
        harmless = self.options.gas_type in _HARMLESS_GASES
        self.apply_overrides(
            limits={"set_flow_rate": {"flow_rate_sccm": {"max": self.options.full_scale_sccm}}},
            risks={} if harmless else {"set_flow_rate": Risk.HIGH},
            source=f"driver {self.driver_name!r}",
        )


class VacuumControllerOptions(SimOptions):
    """Options of :class:`SimVacuumController`."""

    #: Lowest pressure the diaphragm pump reaches (absolute mbar).
    ultimate_pressure_mbar: float = Field(default=2.0, gt=0)
    #: The controller bleeds in room air to raise the pressure, so it cannot exceed it (absolute mbar).
    supply_pressure_mbar: float = Field(default=1013.25, gt=0)
    #: Time constant of the approach to a setpoint (s); depends on the volume pumped.
    pressure_time_constant_s: float = Field(default=15.0, gt=0)
    #: Measuring range of the controller's gauge (absolute mbar).
    sensor_min_mbar: float = Field(default=0.1, gt=0)
    sensor_max_mbar: float = Field(default=1100.0, gt=0)


class SimVacuumController(SimPressureControl, SimDevice):
    """Vacuum controller with a diaphragm pump and a vent valve on one volume (a rotary evaporator, a
    vacuum oven or a desiccator): regulates the absolute pressure between 5 and 1000 mbar, down to about 2
    mbar at best. vent returns the volume to atmosphere and cannot be cancelled; stop_pressure_control
    stops pumping and leaves the volume at its pressure. A new setpoint is refused while venting.

    Specification: setpoints 5 to 1000 mbar absolute, ramps up to 50
    mbar/s, gauge 0.1 to 1100 mbar.  The vent interlock is the mixin's own;
    one capability, nothing to add.
    """

    driver: ClassVar[str] = "sim.vacuum_controller"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated vacuum controller with diaphragm pump"
    Options: ClassVar[type[BaseModel]] = VacuumControllerOptions
    options: VacuumControllerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "set_pressure": {
            "pressure_mbar": {"min": 5, "max": 1000},
            "reference": {"allowed": ["absolute"]},
            "ramp_rate_mbar_s": {"max": 50},
        },
    }


# ---------------------------------------------------------------------------
# plate handling


class PlateSealerOptions(SimOptions):
    """Options of :class:`SimPlateSealer`."""

    #: Seals on a fresh roll.
    sealer_seals_per_roll: int = Field(default=500, ge=0)
    #: Sealing temperature (degC) and time (s) when a command leaves them out.
    sealer_default_c: float = Field(default=170.0, ge=80, le=200)
    sealer_default_s: float = Field(default=2.0, ge=0.5, le=10)
    #: Time constant of the sealing head heating up (s).
    sealer_heat_tau_s: float = Field(default=60.0, gt=0)


class SimPlateSealer(SimPlateSealing, SimDevice):
    """Thermal microplate sealer with a roll of heat seal: seals one SBS-format plate per cycle at 80 to
    200 degC for 0.5 to 10 s. A plate must be on the stage first. The head stays hot between cycles, so a
    cycle takes about ten seconds once it is at temperature, a few minutes from cold.

    Specification: 80 to 200 degC (170 by default), 0.5 to 10 s (2 by
    default), 500 seals to a roll.  The stage and seal-roll checks are the
    mixin's own; one capability, nothing to add.
    """

    driver: ClassVar[str] = "sim.plate_sealer"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated thermal microplate sealer"
    Options: ClassVar[type[BaseModel]] = PlateSealerOptions
    options: PlateSealerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "seal_plate": {"temperature_c": {"min": 80, "max": 200}, "duration_s": {"min": 0.5, "max": 10}},
    }


class PlatePeelerOptions(SimOptions):
    """Options of :class:`SimPlatePeeler`."""

    #: Adhesion time when a command leaves it out (s).
    peeler_default_adhesion_s: float = Field(default=2.5, ge=0.5, le=10)
    #: Chance that a seal stays on the plate (fault injection, drawn from the seeded generator).
    peeler_failure_rate: float = Field(default=0.0, ge=0, le=1)


class SimPlatePeeler(SimPlatePeeling, SimDevice):
    """Automated plate seal remover: peels the foil or heat seal off one SBS-format plate per cycle (about
    13 s) with tape from a roll (400 peels). A plate must be on the stage. A seal that stays on is
    reported as an error once the plate has come back out; after a stop in mid-cycle a person must clear
    the peeler before it peels again.

    Specification: adhesion time 0.5 to 10 s (2.5 by default).  The stage,
    tape and spool checks are the mixin's own; one capability, nothing to
    add.
    """

    driver: ClassVar[str] = "sim.plate_peeler"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated automated plate peeler"
    Options: ClassVar[type[BaseModel]] = PlatePeelerOptions
    options: PlatePeelerOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "peel_plate": {"adhesion_time_s": {"min": 0.5, "max": 10}},
    }


class RobotArmOptions(SimOptions):
    """Options of :class:`SimRobotArm`."""

    #: Taught positions, named after what stands there; source and destination are narrowed to them.
    transport_locations: list[str] = Field(
        default_factory=lambda: [
            "hotel_1_shelf_1",
            "hotel_1_shelf_2",
            "hotel_1_shelf_3",
            "hotel_1_shelf_4",
            "reader_drawer",
            "heater_shaker_nest",
            "sealer_stage",
            "peeler_stage",
        ],
        min_length=1,
    )
    #: Positions that hold a plate when the lab starts (every position has a plate sensor).
    transport_occupied: list[str] = Field(default_factory=lambda: ["hotel_1_shelf_1", "hotel_1_shelf_2"])
    #: Time for one travel of the arm (s), and to reach in, grip or release, and draw back (s).
    transport_travel_s: float = Field(default=3.0, gt=0)
    transport_grip_s: float = Field(default=1.5, gt=0)

    @model_validator(mode="after")
    def _known(self) -> RobotArmOptions:
        if len(set(self.transport_locations)) != len(self.transport_locations):
            raise ValueError("transport_locations must be distinct")
        unknown = sorted(set(self.transport_occupied) - set(self.transport_locations))
        if unknown:
            raise ValueError(f"transport_occupied names positions that are not taught: {unknown}")
        return self


class SimRobotArm(SimLabwareTransport, SimDevice):
    """Plate-moving robot arm with a servo gripper inside a guarded work cell: carries one SBS-format
    plate (plate_96, plate_384, deep_well_96 or plate_96_lidded) between taught positions - hotel shelves
    and instrument nests (locations). move_labware picks and places in one, about ten seconds. Every
    position has a plate sensor (occupied_locations), so an empty source or an occupied destination is
    refused. A door the arm reaches through must be open first.

    Specification: positions from the options (narrowed in ``setup``), 3 s
    per travel.  The gripper and sensor interlocks are the mixin's own.
    Doors of other instruments are not this device's to check: that is an
    interlock between devices, configured in the lab's safety section.
    """

    driver: ClassVar[str] = "sim.robot_arm"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated plate-moving robot arm"
    Options: ClassVar[type[BaseModel]] = RobotArmOptions
    options: RobotArmOptions

    def setup(self) -> None:
        super().setup()
        taught = {"allowed": list(self.options.transport_locations)}
        # The gripper's kinds are published as the parameter's values (and as gripper_labware_types).
        kinds = {"allowed": self._sim_transport_types()}
        self.apply_overrides(
            limits={
                "move_labware": {"source": taught, "destination": taught, "labware_type": kinds},
                "pick_up_labware": {"source": taught, "labware_type": kinds},
                "place_labware": {"destination": taught},
            },
            source=f"driver {self.driver_name!r}",
        )


# ---------------------------------------------------------------------------
# I/O, programs, raw lines


def _default_daq_lines() -> list[dict[str, Any]]:
    return [
        {"channel": "ai0", "signal": "analog", "direction": "input", "label": "self-test cable from ao0"},
        {
            "channel": "ai1",
            "signal": "analog",
            "direction": "input",
            "label": "water bath temperature transmitter, 0-10 V = 0-100 degC",
        },
        {"channel": "ao0", "signal": "analog", "direction": "output", "label": "self-test cable to ai0"},
        {"channel": "di0", "signal": "digital", "direction": "input", "label": "self-test cable from do0"},
        {
            "channel": "di1",
            "signal": "digital",
            "direction": "input",
            "label": "fume hood sash switch, on = sash closed",
        },
        {"channel": "do0", "signal": "digital", "direction": "output", "label": "self-test cable to di0"},
        {
            "channel": "do1",
            "signal": "digital",
            "direction": "output",
            "label": "relay K1: mains socket of the circulation pump (230 V)",
        },
    ]


class DaqOptions(SimOptions):
    """Options of :class:`SimDaq`."""

    #: Every line: channel, signal ('analog' / 'digital'), direction ('input' / 'output') and a
    #: label that says what it is wired to.  The commands' channel parameters are narrowed to them.
    io_channels: list[dict[str, Any]] = Field(default_factory=_default_daq_lines, min_length=1)
    #: Safe state of each output ({output: value}): stop() and set_outputs_safe drive them there.
    #: Outputs not listed go to off / 0 V.
    safe_outputs: dict[str, bool | float] = Field(default_factory=dict)


class SimDaq(SimSignalIo, SimDevice):
    """Data acquisition unit with labelled lines: analog inputs and an output (+/-10 V, 16-bit), digital
    inputs and relay outputs. io_channels says what each line is wired to - read it first. By default
    ai0/ao0 and di0/do0 are joined by a self-test cable, ai1 reads a water bath temperature, di1 the fume
    hood sash, and do1 switches a mains socket (high risk). set_outputs_safe puts every output in its safe
    state.

    Specification: +/-10 V analog, 0.5 mV noise; pulses from 1 ms.  Channel
    names are narrowed to the configured lines in ``setup``, per command
    (an input cannot be written).  Writing ``do1`` is raised to high risk
    with an escalation on ``channel``: an output is as dangerous as what is
    wired to it.
    """

    driver: ClassVar[str] = "sim.daq"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated data acquisition unit"
    Options: ClassVar[type[BaseModel]] = DaqOptions
    options: DaqOptions

    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "write_analog_output": {"voltage_v": {"min": -10, "max": 10}},
    }
    escalations: ClassVar[Mapping[str, list[Escalation]]] = {
        "write_digital_output": [
            Escalation("channel", Risk.HIGH, equals="do1", reason="do1 switches a mains socket (230 V)")
        ],
    }

    def setup(self) -> None:
        super().setup()
        lines = self.options.io_channels
        by_command = {
            "read_analog_input": ("analog", "input"),
            "write_analog_output": ("analog", "output"),
            "read_digital_input": ("digital", "input"),
            "write_digital_output": ("digital", "output"),
        }
        limits: dict[str, Mapping[str, Mapping[str, Any]]] = {}
        for command, (signal, direction) in by_command.items():
            names = [
                str(line.get("channel"))
                for line in lines
                if line.get("signal") == signal and line.get("direction") == direction
            ]
            if names:  # a board without such lines: the mixin refuses every channel name
                limits[command] = {"channel": {"allowed": names}}
        self.apply_overrides(limits=limits, source=f"driver {self.driver_name!r}")


def _default_hplc_methods() -> list[dict[str, Any]]:
    return [
        {
            "program_name": "equilibrate",
            "description": "Equilibrate the C18 column at the starting conditions (95 % water, 5 % "
            "acetonitrile) for 10 min before a sequence. Parameters: flow_ml_min (default 1.0).",
            "duration_s": 600.0,
            "parameters": {"flow_ml_min": 1.0},
            "takes_samples": False,
        },
        {
            "program_name": "gradient_5_95_15min",
            "description": "Reversed-phase gradient, 5 to 95 % acetonitrile in 15 min, UV at 254 nm; one "
            "injection per sample, 15 min each. Needs a sample list (position = autosampler vial, "
            "volume_ul = injection volume, default 10). Parameters: flow_ml_min (default 1.0), "
            "column_temperature_c (default 30.0), detection_nm (default 254).",
            "duration_s": 900.0,
            "parameters": {"flow_ml_min": 1.0, "column_temperature_c": 30.0, "detection_nm": 254},
            "takes_samples": True,
        },
        {
            "program_name": "column_wash",
            "description": "Flush the column with 95 % acetonitrile for 20 min at the end of the day. "
            "Parameters: flow_ml_min (default 0.5).",
            "duration_s": 1200.0,
            "parameters": {"flow_ml_min": 0.5},
            "takes_samples": False,
        },
    ]


class HplcOptions(SimOptions):
    """Options of :class:`SimHplc`."""

    #: The stored methods: program_name, description, duration_s (per sample for a method that
    #: takes samples), parameters ({name: stored value}) and takes_samples.
    programs: list[dict[str, Any]] = Field(default_factory=_default_hplc_methods, min_length=1)


class SimHplc(SimProgramRun, SimDevice):
    """HPLC system (binary pump, autosampler, column oven, UV detector) with three stored methods:
    equilibrate, gradient_5_95_15min and column_wash. programs describes each, with its parameters and
    duration. start_program runs one and returns a data file per injected sample; one run at a time, also
    when someone starts one at the front panel. A gradient run takes 15 minutes per sample. stop_program
    aborts the run.

    Specification: the methods in the options.  Unknown methods and
    parameters, and a second run, are refused by the mixin.  One capability,
    nothing to add.
    """

    driver: ClassVar[str] = "sim.hplc"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated HPLC system"
    Options: ClassVar[type[BaseModel]] = HplcOptions
    options: HplcOptions


class SerialGadgetOptions(SimOptions):
    """Options of :class:`SimSerialGadget`."""

    #: Replies of the gadget besides the IEEE 488.2 common commands ({message: reply}).
    raw_replies: dict[str, str | None] = Field(
        default_factory=lambda: {
            "MEAS?": "23.51",
            "UNIT?": "DEGC",
            "STATUS?": "READY",
            "LED ON": None,
            "LED OFF": None,
        }
    )


class SimSerialGadget(SimRawCommand, SimDevice):
    """A small line-based instrument on a serial port (a temperature sensor with a status LED) that has no
    capability of its own: it can only be talked to in raw text. It answers MEAS? (temperature in degC),
    UNIT?, STATUS?, LED ON / LED OFF and the IEEE 488.2 common commands (*IDN?). send_raw_command is
    switched off until an operator enables it in the lab configuration.

    It exists to show the opt-in ``enable:`` mechanism: a raw command can
    do anything the instrument can, so ``send_raw_command`` is high risk and
    absent until the device's configuration says ``enable:
    [send_raw_command]``.
    """

    driver: ClassVar[str] = "sim.serial_gadget"
    vendor: ClassVar[str] = "labmux"
    model: ClassVar[str] = "Simulated serial line instrument"
    Options: ClassVar[type[BaseModel]] = SerialGadgetOptions
    options: SerialGadgetOptions
