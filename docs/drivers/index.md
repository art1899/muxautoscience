# Drivers that ship with labmux

A *driver* is the code that speaks one kind of instrument's language. In a lab configuration a device
names its driver by its registry name (`driver: mettler.sics_balance`). This page lists every driver
that comes with labmux 0.1.0. Drivers from other packages appear in the same registry once installed;
`labmux plugins` shows what your installation has:

```bash
labmux plugins --group drivers
```

```text
drivers (37):
  mettler.sics_balance  (built in)
  namur.hotplate_stirrer  (built in)
  newera.ne1000  (built in)
  ...
  sim.vacuum_controller  (built in)
```

*Maturity* is what the driver class declares (`Device.maturity`): `simulated` (no hardware
involved; reserved for labmux's own simulators), `experimental` (written from documentation, tested against an emulator only), `community`
(reported working on real hardware by at least one lab) or `verified` (tested on real hardware by its
maintainers). No driver in this release is `community` or `verified`. By default a person approves
every action through an `experimental` driver on real hardware, unless a standing approval covers it
(`supervise_experimental: true`; see [configuration.md](../configuration.md)).

## Drivers for real instruments

All of them are `experimental`: none has been run against its instrument. Each has a section
"Before you trust this driver" (or bridge) that lists what to check with the instrument on the
bench: on its own page, or, for the two YAML drivers, in
[declarative-drivers.md](../declarative-drivers.md#the-shipped-examples).

| driver | for | capabilities | needs | page |
|---|---|---|---|---|
| `mettler.sics_balance` | Mettler-Toledo balances, MT-SICS levels 0 and 1 | `weighing` | `labmux[serial]` on a serial line; nothing over a `tcp` serial-to-Ethernet bridge | [mettler-sics.md](mettler-sics.md) |
| `newera.ne1000` | New Era NE-1000 syringe pumps, RS-232 Basic mode | `syringe_pumping` | `labmux[serial]` on a serial line; nothing over `tcp` | [newera-ne1000.md](newera-ne1000.md) |
| `namur.hotplate_stirrer` | hotplate stirrers with the NAMUR command set (IKA RCT digital, C-MAG HS 7 control and similar); a YAML driver file | `temperature_control`, `temperature_sensing`, `stirring` | `labmux[serial]` (serial only) | [declarative-drivers.md](../declarative-drivers.md#the-shipped-examples) |
| `scpi.power_supply` | SCPI DC power supplies with one output; a YAML driver file | `power_supply` | nothing over `tcp` (port 5025 by default); `labmux[visa]` or `labmux[serial]` for those transports | [declarative-drivers.md](../declarative-drivers.md#the-shipped-examples) |
| `opentrons.robot` | Opentrons OT-2 and Flex over the robot's HTTP API: runs protocols stored on the robot | `program_run` | `labmux[http]` | [opentrons.md](opentrons.md) |
| `opentrons.temperature_module` | a Temperature Module on an Opentrons robot | `temperature_control`, `temperature_sensing` | `labmux[http]` | [opentrons.md](opentrons.md) |
| `opentrons.heater_shaker` | a Heater-Shaker Module on an Opentrons robot | `temperature_control`, `temperature_sensing`, `shaking` | `labmux[http]` | [opentrons.md](opentrons.md) |
| `sila2.device` | a SiLA 2 server, through a bridge that turns the server's features into commands named after them; run only against `unitelabs-sila` test servers | one `sila2_<feature>` per pinned feature, no standard capability | `labmux[sila]` | [sila2.md](sila2.md) |
| `pylabrobot.liquid_handler` | liquid handlers that PyLabRobot 0.2 drives (Hamilton STAR, Vantage, Tecan EVO, ...); a bridge, one channel | `liquid_handling` | `labmux[pylabrobot]`; a real robot also needs `pylabrobot[usb]` | [pylabrobot.md](pylabrobot.md) |

The two YAML drivers have no page of their own: their files,
`src/labmux/drivers/definitions/namur_hotplate_stirrer.yaml` and `scpi_power_supply.yaml`, are the
worked examples of [declarative-drivers.md](../declarative-drivers.md), and the lines marked `VERIFY`
in them are the ones to compare with your instrument's manual. Their "Before you trust this driver"
checklists are in [The shipped examples](../declarative-drivers.md#the-shipped-examples).

What `simulate: true` (or `--simulate`) does with each of them differs:

* `mettler.sics_balance`, `newera.ne1000` and the three `opentrons.*` drivers have a protocol
  emulator of their own; the real driver code runs against it. The three Opentrons devices of one
  robot each get their own emulator, so in a dry run they do not see each other's state.
* `namur.hotplate_stirrer` and `scpi.power_supply` have no emulator. They are replaced by a
  *generic twin*: a simulation built from the simulators of their capabilities. It has the
  driver's standard commands, limits and risks, but none of the driver's own code runs, and facts
  that live in the instrument are the simulator's defaults. `labmux check` warns about this.
* `sila2.device` and `pylabrobot.liquid_handler` simulate themselves. The SiLA 2 bridge contacts no
  server and returns placeholder results; the PyLabRobot bridge runs against a recording back end
  that talks to no hardware.

## Simulated instruments

The 28 `sim.*` drivers are simulated instruments for trying labmux without hardware. Their maturity
is `simulated` and they need no extra. `labmux init` writes a bench of eleven of them;
[`examples/full_bench.yaml`](../../examples/full_bench.yaml) has each of them once. The options each
one takes are documented with its class in `src/labmux/sim/instruments.py`. Simulated instruments do
not share samples: what the liquid handler pipettes is not what the plate reader reads.

| driver | instrument | capabilities |
|---|---|---|
| `sim.balance` | analytical balance | `weighing` |
| `sim.barcode_reader` | fixed-mount barcode reader | `barcode_reading` |
| `sim.centrifuge` | refrigerated benchtop centrifuge | `centrifugation`, `door_control` |
| `sim.conductivity_meter` | benchtop conductivity meter | `conductivity_sensing` |
| `sim.daq` | data acquisition unit | `signal_io` |
| `sim.heater_shaker` | microplate heater-shaker | `shaking`, `temperature_control`, `temperature_sensing` |
| `sim.hotplate_stirrer` | hotplate stirrer | `stirring`, `temperature_control`, `temperature_sensing` |
| `sim.hplc` | HPLC system | `program_run` |
| `sim.imager` | plate imager | `imaging` |
| `sim.incubator` | CO2 incubator | `atmosphere_control`, `door_control`, `temperature_control`, `temperature_sensing` |
| `sim.liquid_handler` | single-channel pipetting robot | `liquid_handling` |
| `sim.mass_flow_controller` | thermal mass flow controller | `gas_flow_control` |
| `sim.peristaltic_pump` | peristaltic pump | `pumping` |
| `sim.ph_meter` | benchtop pH meter | `ph_sensing`, `temperature_sensing` |
| `sim.plate_peeler` | automated plate peeler | `plate_peeling` |
| `sim.plate_reader` | multimode microplate reader | `absorbance_reading`, `fluorescence_reading`, `luminescence_reading`, `door_control`, `shaking`, `temperature_control`, `temperature_sensing` |
| `sim.plate_sealer` | thermal microplate sealer | `plate_sealing` |
| `sim.power_supply` | 30 V / 5 A bench power supply | `power_supply` |
| `sim.pressure_gauge` | capacitance pressure gauge | `pressure_sensing` |
| `sim.reagent_dispenser` | bulk reagent dispenser | `bulk_dispensing` |
| `sim.robot_arm` | plate-moving robot arm | `labware_transport` |
| `sim.selector_valve` | six-port selector valve | `valve_switching` |
| `sim.serial_gadget` | serial line instrument | `raw_command` |
| `sim.spectrophotometer` | double-beam UV-Vis spectrophotometer | `cuvette_spectrophotometry` |
| `sim.syringe_pump` | syringe pump with distribution valve | `syringe_pumping`, `valve_switching` |
| `sim.thermocycler` | 96-well thermal cycler | `thermocycling`, `door_control`, `temperature_sensing` |
| `sim.thermometer` | Pt100 thermometer | `temperature_sensing` |
| `sim.vacuum_controller` | vacuum controller with diaphragm pump | `pressure_control`, `pressure_sensing` |

What each capability's commands and properties are: [capabilities.md](../capabilities.md).

## No driver for your instrument

* A line-based protocol (serial, TCP) often needs only a YAML file:
  [declarative-drivers.md](../declarative-drivers.md).
* Anything else is a Python class: [writing-drivers.md](../writing-drivers.md).
* An instrument with a SiLA 2 server, or a liquid handler that PyLabRobot drives, may be reachable
  through one of the two bridges above.
