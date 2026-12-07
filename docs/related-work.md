# Related work

labmux sits between laboratory instruments and AI models. Other projects and standards cover parts
of the same ground: instrument interfaces (SiLA 2, OPC UA LADS), vendor APIs (the Opentrons HTTP
API), instrument libraries (PyLabRobot, PyVISA), protocol languages (Autoprotocol) and other servers
that give a model instruments over MCP (LabMCP and others). This page says what each one is and how
labmux relates to it: whether it builds on it, reaches it through a bridge, or does something
different.

Statements about other projects come from the sources listed under each heading, read on
2026-12-06. Version numbers are the latest stable release on the Python Package Index on that day
(pre-releases are named where they matter). If a project has changed since, its own documentation is
right and this page is out of date.

## In short

| project | what it is | labmux and it |
|---|---|---|
| SiLA 2 | a standard for instrument interfaces over the network | labmux is a SiLA 2 *client*: the `sila2.device` bridge connects to a SiLA 2 server (run only against test servers built with `unitelabs-sila`; see [drivers/sila2.md](drivers/sila2.md)) |
| OPC UA LADS | an OPC UA information model for laboratory and analytical devices | no connection in code |
| Opentrons HTTP API | the web server on every OT-2 and Flex robot | labmux is a client: three `opentrons.*` drivers |
| PyLabRobot | a Python library for liquid handlers and other lab automation equipment | labmux wraps its 0.2 liquid handler: the `pylabrobot.liquid_handler` bridge |
| PyVISA, SCPI | a Python package for VISA, the instrument I/O library specification, and a command language many instruments speak | labmux's `visa` transport uses PyVISA; `scpi.power_supply` speaks SCPI |
| LabMCP and others | MCP servers that give a model instruments | the same aim; labmux serves a whole lab through one fixed set of tools |
| Autoprotocol | a JSON format for describing experiments | no connection in code; labmux protocols are a smaller, different format |

## SiLA 2

**What it is.** SiLA 2 is a laboratory standard for instrument interfaces. A SiLA 2 server, built
into an instrument or running on a gateway computer, offers *features*. Each feature is described by
an XML feature definition (FDL) that lists its commands, properties, metadata and errors; clients
talk to the server over gRPC. The standardisation group publishes the schemas and its feature
definitions in the `sila_base` repository (MIT licence). Of the 63 feature definitions there, the
ones under `org/silastandard/instruments` are `CoverController` and two labware transfer features;
the rest are core services (`SiLAService`, `LockController`, `CancelController`, ...), examples,
tests and vendor features. There is no standard feature for shaking, weighing, pipetting or
centrifugation: a SiLA shaker's commands are whatever its vendor defined.

**How labmux relates.** labmux reaches SiLA 2 servers through its `sila2.device` bridge, built on the
`unitelabs-sila` library (0.14.2, MIT). An operator fetches a server's feature definitions once,
reviews them and pins them in the configuration; labmux builds the device's commands from those
files and refuses to work with a server whose definitions differ. Each SiLA feature becomes a
labmux capability `sila2_<feature>` with snake_case names; it is not mapped onto labmux's standard
capabilities, so a SiLA shaker does not offer `start_shaking`. The bridge was exercised only against
servers built with the same library, on one computer. Details and limits: [drivers/sila2.md](drivers/sila2.md).

**Where they differ.** SiLA 2 standardises how an instrument describes and offers its functions; it
leaves the vocabulary of device functions mostly to vendors. labmux defines that vocabulary itself:
32 capabilities with fixed command names, parameter names that carry their units (`speed_rpm`,
`volume_ul`), and a risk level for every command ([capabilities.md](capabilities.md)). labmux does
not export its capabilities as SiLA feature definitions and does not act as a SiLA 2 server.

Sources: [SiLA2/sila_base](https://gitlab.com/SiLA2/sila_base) (repository at commit `58290aa`,
2026-06-01: README, licence, `schema/FeatureDefinition.xsd`, the framework's `protobuf/` files and
the list of `feature_definitions/`);
[unitelabs-sila](https://gitlab.com/unitelabs/sila2/sila-python) (README) and its
[package page](https://pypi.org/project/unitelabs-sila/).

## OPC UA LADS

**What it is.** LADS, the Laboratory and Analytical Device Standard, is published by the OPC
Foundation as OPC 30500-1 (version 1.0.0, 2023-11-30), an OPC UA information model. Its NodeSet
defines, among others, `LADSDeviceType`, `FunctionalUnitType`, function types such as
`AnalogControlFunctionType`, `AnalogScalarSensorFunctionType` and `CoverFunctionType`, and
`ProgramManagerType` with a `StartProgram` method. Like SiLA 2, it defines general shapes - a
controlled value, a sensor, a cover, a program - rather than a list of device classes.

**How labmux relates.** No labmux code reads or writes OPC UA. The ideas overlap: a LADS functional
unit with control and sensor functions corresponds roughly to a labmux device with capabilities such
as `temperature_control` and `temperature_sensing`, and LADS programs to labmux's `program_run`
capability. Reaching a LADS instrument from labmux would need a bridge driver, as for SiLA 2; none
exists.

Sources: the LADS directory of the OPC Foundation's NodeSet repository
([README](https://raw.githubusercontent.com/OPCFoundation/UA-Nodeset/latest/LADS/README.md) and
`Opc.Ua.LADS.NodeSet2.xml`, version 1.0.0, publication date 2023-11-30). The specification text on
the OPC Foundation's reference site could not be opened from where this page was written.

## The Opentrons HTTP API

**What it is.** Every Opentrons OT-2 and Flex robot runs a web server, the robot-server ("the
webservice that runs the Opentrons Flex and Opentrons OT-2", in its README), with endpoints for
executing protocols and controlling the hardware. Protocols are written with the `opentrons` Python
package (10.1.0, Apache-2.0), which its package page describes as a framework for writing automated
biology lab protocols.

**How labmux relates.** labmux is a client of that HTTP API through three drivers:
`opentrons.robot` runs protocols that are stored on the robot and that the operator listed in the
configuration (labmux's `program_run` capability), and uploads protocol files from a directory the
operator chose; `opentrons.temperature_module` and `opentrons.heater_shaker` drive modules through
the robot's stateless command endpoint. labmux does not write Opentrons protocols and does not
pipette step by step on an Opentrons robot. The drivers were written from the robot-server's source
and tested only against an emulator. Details: [drivers/opentrons.md](drivers/opentrons.md).

Sources: the robot-server
[README](https://raw.githubusercontent.com/Opentrons/opentrons/edge/robot-server/README.rst) in the
Opentrons repository; the [`opentrons` package page](https://pypi.org/project/opentrons/).

## PyLabRobot

**What it is.** PyLabRobot describes itself as "a hardware agnostic, pure Python library for liquid
handling robots, plate readers, pumps, scales, heater shakers, and other lab automation equipment"
(MIT licence). Some of its drivers talk to a machine's firmware directly; its README says: "If you
use a firmware driver, such as the STAR driver provided here, you do so at your own risk." The latest
stable release is 0.2.2 (2026-07-30); a pre-release, 1.0.0b1, followed on 2026-09-28.

**How labmux relates.** The `pylabrobot.liquid_handler` bridge puts PyLabRobot's 0.2 liquid handler
behind labmux's standard `liquid_handling` capability, with one channel, labware only from the
configuration, and a check of every request against PyLabRobot's tip and volume trackers. It uses
only the 0.2 API (the `labmux[pylabrobot]` extra installs 0.2.x) and has never been connected to a
robot. PyLabRobot's other machines are not
bridged. Details: [drivers/pylabrobot.md](drivers/pylabrobot.md).

**Where they differ.** PyLabRobot is a library for people who write Python protocols; it has no
approval step, risk levels or audit log of its own, and does not need them for that use. labmux adds
those around whatever it reaches, including PyLabRobot.

Sources: the PyLabRobot
[README](https://raw.githubusercontent.com/PyLabRobot/pylabrobot/main/README.md) and its
[package page](https://pypi.org/project/pylabrobot/).

## PyVISA and SCPI

**What they are.** VISA, the Virtual Instrument Software Architecture, is a specification for the
I/O libraries of test and measurement instruments; several vendors offer VISA libraries. PyVISA
(1.16.2, MIT) is "a Python package for support of the Virtual Instrument Software Architecture
(VISA), in order to control measurement devices and test equipment via GPIB, RS232, Ethernet or
USB"; it wraps a vendor's VISA library or serves as a front end for the pure-Python PyVISA-py. SCPI
is a command language that many such instruments speak (`*IDN?`, `VOLT 5`, `OUTP ON`). The SCPI
specification could not be opened from where this page was written, so nothing here rests on it.

**How labmux relates.** labmux builds on both. Its `visa` transport (`pip install 'labmux[visa]'`)
runs PyVISA calls in a worker thread of their own; it was developed against PyVISA's simulation
backend (pyvisa-sim), not against instruments. The `tcp` transport reaches an instrument's raw SCPI socket
(port 5025) without PyVISA. The shipped YAML driver `scpi.power_supply` speaks SCPI to a DC power
supply. The `raw_command` capability sends one message in an instrument's own command language;
it is absent unless the configuration enables it for a device, it is high risk, and a person is
asked every time. PyVISA is a transport here; it has no notion of capabilities, risk or approval,
which labmux adds above it.

Sources: the PyVISA [README](https://raw.githubusercontent.com/pyvisa/pyvisa/main/README.rst) and
[package page](https://pypi.org/project/PyVISA/).

## LabMCP and other instrument MCP projects

The Model Context Protocol (MCP) lets an AI application call tools that a separate server offers.
Several projects use it to give a model laboratory instruments.

**LabMCP** (K-Dense, `labmcp` 0.1.2, Apache-2.0) is the closest. Its README lists 32 servers with
411 tools: one MCP server per instrument family, one tool per operation. It offers a simulator per
server (`--simulate`), a read-only mode in which "stop and switch-off actions still work", limits
given on the command line (`--limit max_temperature_c=60`), "a record of every command", and marks
actions that heat, move, dispense or switch on power as hazardous "so your AI app asks before running
them". Its
README marks every server as "simulated": not yet confirmed on a real instrument. It also has a
SiLA 2 server and servers for New Era pumps, Mettler-Toledo balances and Opentrons robots.

**Labwire** (`labwire` 0.5.0, Apache-2.0) is a draft protocol of its own ("think 'MCP for lab
equipment'") with an MCP adapter: JSON Schema commands, mandatory UCUM units, safety classes S0 to
S3 in which hazardous actions need "an operator grant an agent cannot mint", and signed run
manifests. Its reference implementation ships three simulated instruments.

**OpenLabAI** (MIT) exposes liquid handlers to a model as "a small set of structured tools". Its
OT-2 server executes a protocol only after an explicit approval; its README records which calls
passed against a physical OT-2 on 2026-11-20 and that no liquid has been moved through that server.

**How labmux differs.** The aim is shared: a model operates instruments within limits that people
set. The design differs in four ways.

* **One server, a whole lab, eleven tools.** labmux gives a model the same eleven tools
  (`list_devices`, `describe_device`, `execute_command`, `stop_device`, `emergency_stop`, ...) for
  any lab. The instruments are data the model looks up with `describe_device`, not tools of their
  own, so a lab of thirty instruments still has eleven tools. Why: [concepts.md](concepts.md).
* **Approval happens in labmux, not in the client.** Where LabMCP relies on the AI application to
  ask before a tool marked hazardous runs, labmux decides itself which requests need a person, and
  asks through its own terminal chat or operator console. A dialog shown by an MCP client may
  approve only up to `moderate` risk by default, because labmux cannot tell whether a person
  answered it. No tool argument means "approved".
* **One pipeline, one emergency stop, one audit log** for every request from every front end - a
  model through MCP, the terminal chat, the browser console, the command line, a Python script.
* **A shared vocabulary.** A shaker is `shaking` with `start_shaking(speed_rpm=...)` whatever its
  make, so one request works against two different instruments.

None of these projects, labmux included, has a driver that its own documentation calls verified on
real hardware, except where OpenLabAI's README records its partial OT-2 run. labmux's state:
[drivers/index.md](drivers/index.md).

Sources: the READMEs of
[LabMCP](https://raw.githubusercontent.com/K-Dense-AI/lab-instrument-mcps/main/README.md),
[Labwire](https://raw.githubusercontent.com/benchwire/labwire/main/README.md) and
[OpenLabAI](https://raw.githubusercontent.com/nygmeta/OpenLabAI/main/README.md); the package pages
of [labmcp](https://pypi.org/project/labmcp/) and [labwire](https://pypi.org/project/labwire/).

## Autoprotocol

**What it is.** Autoprotocol describes an experiment as JSON: a list of instructions (`seal`,
`spin`, ...) acting on named containers, with quantities written as strings such as
`"165:celsius"` and `"1:minute"`. Its README calls it "the standard way to express experiments in
life science". The Python library that generates it, `autoprotocol` (BSD), had its latest release,
10.3.0, on 2023-04-26.

**How labmux relates.** No labmux code reads or writes Autoprotocol. labmux has a protocol format of
its own for the `run_protocol` tool: a list of steps - a command on a device, a wait, a wait until a
property reaches a value, a read - that is checked as a whole, approved once and run in order, with
no branching and no data passed between steps. It addresses instruments, not containers, and its
numbers are numbers with the unit in the parameter's name (`temperature_c: 165`), so a wrong unit
fails schema validation before anything runs. Translating an Autoprotocol document into labmux
steps would need a mapping from instructions and containers to devices and commands; none exists.

Sources: the autoprotocol-python
[README](https://raw.githubusercontent.com/autoprotocol/autoprotocol-python/master/README.rst) and
[package page](https://pypi.org/project/autoprotocol/).

## What 0.1 does not connect to

The gaps named on this page - a SiLA 2 server side, a mapping of SiLA features onto standard
capabilities, OPC UA, PyLabRobot's other machines, Autoprotocol import - are listed with the rest of
what 0.1 leaves out in [roadmap.md](roadmap.md).
