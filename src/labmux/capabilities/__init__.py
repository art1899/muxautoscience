"""The standard capability library.

A *capability* is a vendor-neutral description of something instruments do -
shaking, weighing, holding a temperature - as a set of commands and properties
with units, ranges, risk levels and documentation.  A driver implements the
capabilities its instrument offers; a model that has learned ``shaking`` can
use every shaker.

Import capabilities from here::

    from labmux import Device
    from labmux.capabilities import Shaking, TemperatureControl

    class MyHeaterShaker(TemperatureControl, Shaking, Device):
        ...

:data:`STANDARD` lists every capability of the library, grouped the way the
catalogue in ``docs/capabilities.md`` presents them.  Capabilities defined
elsewhere - in your own package, registered under the ``labmux.capabilities``
entry-point group - are just as usable; what makes these "standard" is that
they ship with labmux, are checked against each other (no two share a command
or property name) and each come with a simulator.
"""

from __future__ import annotations

from labmux.capabilities.absorbance_reading import AbsorbanceReading, AbsorbanceReadout, AbsorbanceResult
from labmux.capabilities.atmosphere_control import AtmosphereControl
from labmux.capabilities.barcode_reading import BarcodeReading, BarcodeResult
from labmux.capabilities.bulk_dispensing import BulkDispensing
from labmux.capabilities.centrifugation import Centrifugation, SpinResult
from labmux.capabilities.conductivity_sensing import (
    ConductivityCalibration,
    ConductivityReading,
    ConductivitySensing,
)
from labmux.capabilities.cuvette_spectrophotometry import CuvetteSpectrophotometry, Spectrum
from labmux.capabilities.door_control import DoorControl
from labmux.capabilities.fluorescence_reading import FluorescenceReading, FluorescenceResult
from labmux.capabilities.gas_flow_control import GasFlowControl
from labmux.capabilities.imaging import ImageResult, Imaging
from labmux.capabilities.labware_transport import LabwareTransport
from labmux.capabilities.liquid_handling import DeckEntry, LiquidHandling, TransferResult
from labmux.capabilities.luminescence_reading import LuminescenceReading, LuminescenceResult
from labmux.capabilities.ph_sensing import PhCalibration, PhReading, PhSensing
from labmux.capabilities.plate_peeling import PlatePeeling
from labmux.capabilities.plate_sealing import PlateSealing
from labmux.capabilities.power_supply import PowerSupply
from labmux.capabilities.pressure import PressureControl, PressureSensing
from labmux.capabilities.program_run import ProgramInfo, ProgramResult, ProgramRun, Sample
from labmux.capabilities.pumping import Pumping, PumpingResult
from labmux.capabilities.raw_command import RawCommand, RawResponse
from labmux.capabilities.shaking import Shaking
from labmux.capabilities.signal_io import AnalogReading, DigitalReading, IoChannel, SignalIo
from labmux.capabilities.stirring import Stirring
from labmux.capabilities.syringe_pumping import SyringePumping, SyringeResult
from labmux.capabilities.temperature import TemperatureControl, TemperatureSensing
from labmux.capabilities.thermocycling import ProfileResult, ProfileStage, ProfileStep, Thermocycling
from labmux.capabilities.types import (
    PLATE_LAYOUTS,
    WELL_PATTERN,
    PlateFormat,
    Well,
    Wells,
    check_wells,
    plate_wells,
    row_label,
    well_position,
)
from labmux.capabilities.valve_switching import ValveSwitching
from labmux.capabilities.weighing import Weighing, WeightReading
from labmux.capability import Capability

__all__ = [
    "PLATE_LAYOUTS",
    "STANDARD",
    "WELL_PATTERN",
    "AbsorbanceReading",
    "AbsorbanceReadout",
    "AbsorbanceResult",
    "AnalogReading",
    "AtmosphereControl",
    "BarcodeReading",
    "BarcodeResult",
    "BulkDispensing",
    "Centrifugation",
    "ConductivityCalibration",
    "ConductivityReading",
    "ConductivitySensing",
    "CuvetteSpectrophotometry",
    "DeckEntry",
    "DigitalReading",
    "DoorControl",
    "FluorescenceReading",
    "FluorescenceResult",
    "GasFlowControl",
    "ImageResult",
    "Imaging",
    "IoChannel",
    "LabwareTransport",
    "LiquidHandling",
    "LuminescenceReading",
    "LuminescenceResult",
    "PhCalibration",
    "PhReading",
    "PhSensing",
    "PlateFormat",
    "PlatePeeling",
    "PlateSealing",
    "PowerSupply",
    "PressureControl",
    "PressureSensing",
    "ProfileResult",
    "ProfileStage",
    "ProfileStep",
    "ProgramInfo",
    "ProgramResult",
    "ProgramRun",
    "Pumping",
    "PumpingResult",
    "RawCommand",
    "RawResponse",
    "Sample",
    "Shaking",
    "SignalIo",
    "Spectrum",
    "SpinResult",
    "Stirring",
    "SyringePumping",
    "SyringeResult",
    "TemperatureControl",
    "TemperatureSensing",
    "Thermocycling",
    "TransferResult",
    "ValveSwitching",
    "Weighing",
    "WeightReading",
    "Well",
    "Wells",
    "check_wells",
    "plate_wells",
    "row_label",
    "well_position",
]

#: Every capability of the standard library.
STANDARD: tuple[type[Capability], ...] = (
    # Temperature and mixing
    TemperatureSensing,
    TemperatureControl,
    Shaking,
    Stirring,
    Thermocycling,
    AtmosphereControl,
    # Separation and weighing
    Centrifugation,
    Weighing,
    # Liquids
    LiquidHandling,
    BulkDispensing,
    Pumping,
    SyringePumping,
    ValveSwitching,
    # Gases, pressure and power
    PressureSensing,
    PressureControl,
    GasFlowControl,
    PowerSupply,
    # Measurement
    AbsorbanceReading,
    FluorescenceReading,
    LuminescenceReading,
    CuvetteSpectrophotometry,
    Imaging,
    PhSensing,
    ConductivitySensing,
    BarcodeReading,
    # Labware handling
    LabwareTransport,
    DoorControl,
    PlateSealing,
    PlatePeeling,
    # Generic
    SignalIo,
    ProgramRun,
    RawCommand,
)
