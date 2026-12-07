# Opentrons OT-2 and Flex over HTTP - `opentrons.robot`, `opentrons.temperature_module`, `opentrons.heater_shaker`

> **Experimental. Never run against a robot.** These drivers were written from the source code of
> Opentrons' robot server (Flex software 10.1.0, OT-2 software 26.6.0), its integration tests and the
> `opentrons` 10.1.0 package's data models. They are tested only against `OpentronsEmulator`, a model of
> that API written by the same people from the same sources, and against a few JSON bodies copied from
> those sources. Nobody has connected them to an OT-2, a Flex or a real `robot-server` process. Work
> through [Before you trust this bridge](#before-you-trust-this-bridge) with the robot in front of you
> before you rely on it, and report what you find.

Source: `src/labmux/drivers/opentrons_http.py` (drivers `OpentronsRobot`, `OpentronsTemperatureModule`,
`OpentronsHeaterShaker`; emulator `OpentronsEmulator`). Tests: `tests/test_driver_opentrons.py`.

## What it reaches

Every Opentrons robot runs a web server on port 31950 - the one the Opentrons App talks to. The three
drivers use it, and share one robot:

| driver | capability | what it does |
|---|---|---|
| `opentrons.robot` | `program_run` | lists and runs protocols stored on the robot; uploads protocol files from a directory you choose; homes the gantry; rail lights; pause and resume |
| `opentrons.temperature_module` | `temperature_control` | a Temperature Module (GEN2) on that robot |
| `opentrons.heater_shaker` | `temperature_control`, `shaking` | a Heater-Shaker Module on that robot, with its labware latch |

The same drivers serve the OT-2 and the Flex; the robot says which it is when the device connects.

### The robot: `opentrons.robot`

| labmux | what it does |
|---|---|
| `programs` | the protocols a caller may run, each described from the protocol's own metadata and the robot's analysis (pipettes, labware and slots, run-time parameters, number of steps) |
| `start_program(program_name, parameters)` | creates a run, presses play, follows it to its end and returns the run id, the time it took and links to its output files |
| `stop_program()` | stops the current run (a stop command: never held back) |
| `active_program`, `run_status` | the current run's protocol and status |
| `pause_run()` | pauses after the step under way; says whether the robot has paused yet |
| `resume_run()` | resumes a paused run - the robot moves again (moderate risk) |
| `upload_protocol(file_name)` | sends a file from `protocols_dir` to the robot, waits for the robot's analysis, returns its result |
| `home_gantry()` | homes the gantry and pipettes (moderate risk, cannot be halted once started) |
| `set_lights(is_on)`, `lights_on` | rail lights |
| `door_open`, `estop_engaged` | Flex only; null on an OT-2 |
| `attached_pipettes` | what is on the mounts |

A **program** is a protocol that is (1) listed by file name in the option `programs`, (2) stored on the
robot, and (3) whose latest analysis on the robot is `ok`. Nothing else is offered, whatever else is
stored on the robot. When the same file name has been uploaded several times, the newest upload counts.
`samples` and `run_label` of the standard capability are not offered: an Opentrons protocol has neither.
`parameters` are the protocol's *run-time parameters*: they are checked against the definitions in the
robot's analysis (names, types, ranges, choices); a run with non-default values is analysed again by the
robot first and refused unless that analysis is `ok` as well. CSV-file parameters are not supported.

**Protocol code reaches the robot only through `upload_protocol`,** and only from files an operator
placed in `protocols_dir`. The file name must be a bare name (`pcr_setup.py`; letters, digits, `_ . -`,
ending in `.py` or `.json`): no directories, no `..`, no symbolic links, nothing but plain files of at
most `max_protocol_bytes`. labmux never sends text written by a caller or a model.

While a run goes on, `start_program` reports progress (steps done / steps in the analysis) and the run's
state. States that need a person - `paused`, `blocked-by-open-door`, `awaiting-recovery*` - are reported
and waited out; labmux never resumes a run by itself. A run that ends `failed` raises an error carrying
the robot's own error texts. One that ends `stopped` - by `stop_program`, a stop of the device or the
robot's own controls - never returns a result either: it ends with the code `stopped` (labmux's
`CommandStoppedError`; under a lab the job is *cancelled*), as does a `start_program` that a stop
reached between creating its run and pressing play.

### The modules

Both use the robot's *stateless command* endpoint (`POST /commands`), which needs no run. The module is
the one whose serial number is in the option `serial_number`, or the only one of its kind on the robot.

| | Temperature Module | Heater-Shaker |
|---|---|---|
| `set_temperature` | 4 to 95 degC | 37 to 95 degC |
| `start_shaking(speed_rpm, duration_s)` | - | 200 to 3000 rpm; waits until the speed is reached; with `duration_s` stops at the end |
| `stop_shaking`, `stop_temperature_control` | - / yes | yes / yes |
| `lock_plate`, `unlock_plate`, `plate_locked` | - | the labware latch |
| `labware_latch_state` | - | the latch as the robot reports it (`idle_open`, `idle_closed`, `opening`, ...) |
| `temperature_c`, `target_temperature_c`, `shaking_speed_rpm` | yes | yes |

The ranges are Opentrons' published specifications (not checked against a source in this work); the
robot's own software accepts -9 to 99 degC (Temperature Module) and 0 to 95 degC, 200 to 3000 rpm
(Heater-Shaker). The Temperature Module rounds a setpoint to whole degrees; read `target_temperature_c`.

The Heater-Shaker refuses to shake with the latch open and to open the latch while shaking; labmux
checks both before asking anyone to approve, and the robot checks again. **The robot refuses all module
commands while a protocol run is active** - the run then controls the modules - and labmux turns that
into an `interlock` error that says what to call first.

## Network and security - read this first

* **No TLS and no authentication.** An OT-2, and a Flex without Opentrons' access control, accept
  commands from anyone who can reach port 31950. Anyone on that network can move the robot, upload and
  run protocols, and see what runs. **Put the robot on an isolated network** (a dedicated switch or VLAN
  shared only with the labmux host), never on a building or guest network.
* **Flex access control ("Compliance Ready Software") is not supported.** A robot that demands
  credentials answers HTTP 401, 403 or 451; labmux then refuses with an error that says so. Reads such
  as `/health` stay open on such a robot, so the refusal comes with the first command, not at connect.
* What runs on the robot is what is stored there under an allowed file name. Anyone on the robot's
  network can upload a protocol with the same file name; the newest upload counts. Isolating the
  network is what prevents that. The description of every program in `programs` shows its stored id and
  upload time. An approval request for `start_program` shows the same facts, read from the robot when
  approval is asked (`Device.approval_context`): the title, author and description as the protocol's
  author wrote them, pipettes, labware, run-time parameters, the number of steps, the stored id and the
  upload time. The robot is asked again when the run starts, so a protocol replaced in between is the
  one that runs; isolating the network still matters.

## Before you trust this bridge

With the robot on the bench, its deck empty or set up for a harmless water protocol:

1. Connect with `robot_model` set and check `identify` (model, serial, software version). Compare the
   software version with the ones above; newer versions may differ.
2. Read every property. `door_open` and `estop_engaged` must match the robot (open the door, press the
   E-stop on a Flex).
3. Upload a protocol with `upload_protocol`; compare the reported labware, pipettes, parameters and
   step count with the Opentrons App.
4. Run it with `start_program` and watch progress; open the door during the run (Flex) and check that the
   run waits and that labmux does not resume it.
5. Start a long protocol and call `stop_program`; time how long the robot takes to reach `stopped`, and
   set `stop_wait_s` to more than that (a stop never waits longer than 80 % of the lab's
   `safety.stop_timeout_s`, default 10 s; raise that too if needed). `stop_program` returns only when
   the robot reports the run `stopped`, not when it has accepted the stop request: the robot's `stop`
   action is asynchronous, and its acceptance says nothing about the gantry. This departs from the
   standard's rule that a stop command returns once the instrument has accepted the stop; measure how
   long it takes on your robot.
6. Cancel a running `start_program` job; the run must end `stopped`.
7. Call `home_gantry` and, during the move, `stop()`: it must raise "cannot be halted".
8. Modules: set temperatures, shake with the latch open (refused) and closed, try to open the latch
   while shaking (refused); call `stop()` and check that heating and shaking end.
9. Pull the network cable during a run: the error must say the outcome is unknown (`outcome_unknown`,
   and the device is out of service until it is reconnected); check the robot.
10. Check every item under [Not verified](#not-verified) that applies to your robot.

## Configuration

A complete configuration for a Flex with a Temperature Module and a Heater-Shaker, sharing one
transport. It was loaded with `load_config` and `build_lab(..., simulate=True)` by the test-suite
(`test_the_documented_configuration_runs_in_simulation`):

```yaml
lab:
  name: Liquid handling bay

transports:
  flex_http:
    type: http
    base_url: "http://192.168.50.10:31950"   # the robot's address on its isolated network
    timeout_s: 15

devices:
  ot_flex:
    driver: opentrons.robot
    name: Opentrons Flex
    notes: Deck layout for the PCR protocols; tip racks in A3 and B3.
    transport: flex_http
    options:
      robot_model: Flex                     # refused at connect if another model answers
      programs: [demo.py, pcr_setup.py]     # file names callers may run
      protocols_dir: /srv/labmux/opentrons  # where upload_protocol reads from
      stop_wait_s: 8
    identity:
      serial: "FLX*"                        # the robot's serial number from /health
    risks:
      start_program: high                   # an enclosure-less deck, people nearby
      home_gantry: high

  ot_temp:
    driver: opentrons.temperature_module
    name: Temperature Module (slot D1)
    transport: flex_http
    options:
      serial_number: TDV21P20201230         # optional when only one is attached

  ot_heater_shaker:
    driver: opentrons.heater_shaker
    name: Heater-Shaker (slot D3)
    transport: flex_http
    limits:
      start_shaking: {speed_rpm: {max: 1500}}
```

`limits` and `risks` work as for any driver (they only tighten). To raise the risk of one program only,
use an escalation on `program_name`:

```yaml
    escalations:
      start_program:
        - {param: program_name, equals: pcr_setup.py, risk: high, reason: "runs the thermocycler at 98 degC"}
```

### Options

Common to the three drivers:

| option | default | meaning |
|---|---|---|
| `robot_model` | none | `OT-2` or `Flex`; refused at connect if the robot is the other one. Also the model simulated (Flex if unset). |
| `poll_interval_s` | 1.0 | how often a run, an analysis or a command is polled |
| `command_wait_s` | 120 | longest wait for a module or homing command to end; after that its outcome is unknown |
| `stop_wait_s` | 8 | how long `stop()` waits for the robot to confirm a stopped run; never more than 80 % of the lab's `safety.stop_timeout_s` |
| `time_scale` | 1.0 | **simulation only**: how much faster the emulated robot runs. Ignored with a real robot. |

`opentrons.robot` also takes `programs` (list of file names; empty means nothing can be run),
`protocols_dir` (absent: `upload_protocol` is refused; in a lab configuration a relative path is taken
relative to the configuration file, in Python it must be absolute), `analysis_wait_s` (300) and
`max_protocol_bytes` (1 MiB). The modules take `serial_number`.

The transport is labmux's `http` transport (`pip install 'labmux[http]'`). The drivers send the
`Opentrons-Version: 4` header themselves on every request; you do not need to configure it. Robot
software older than 6.3 (which serves API version 3) is refused at connect.

## Risks and their defaults

| command | risk | notes |
|---|---|---|
| `start_program` | moderate | the capability's default; approvers see the program's description. Raise it to `high` (above) where people work next to an open deck, or per program with an escalation. |
| `resume_run` | moderate | the robot moves again |
| `home_gantry` | moderate | gantry motion across the deck; cannot be halted from software. Raise to `high` for robots without an enclosure. |
| `upload_protocol` | low | moves nothing; only files from `protocols_dir` |
| `pause_run`, `set_lights` | low | |
| `stop_program`, `stop_shaking`, `stop_temperature_control` | low, stop commands | never held back |
| `set_temperature` | low; moderate above 60 degC | capability default |
| `start_shaking` | low; moderate above 2000 rpm | capability default |
| `lock_plate`, `unlock_plate` | low | |

Reads are all HTTP GETs and have no effect on the robot. One exception to "no effect" is known only
from a third-party client: on a Flex `GET /instruments` (behind `attached_pipettes`) may refresh the
robot's instrument state, so labmux refuses to read it while a run is active.

## What stop does - and does not do

* **A run** is stopped with the robot's `stop` action. That is asynchronous: the run passes through
  `stop-requested` to `stopped`. `stop()` and `stop_program` wait up to `stop_wait_s` (at most 80 % of
  the lab's `stop_timeout_s`) and return only when the robot reports a terminal state; otherwise they raise an error saying that
  the robot may still be moving. A cancelled `start_program` sends the stop action itself, and the lab's
  `stop()` follows. A stop requested while `start_program` is between creating its run and pressing play
  keeps it from pressing play.
* **Homing cannot be halted** through the API - not by cancelling, not by stop. While a homing command
  runs, `stop()` raises an error telling the person at the bench to use the E-stop or the power switch.
  `home_gantry` is therefore declared not cancellable.
* **Modules**: `stop()` on the Heater-Shaker stops shaking and switches heating off; on the Temperature
  Module it switches temperature control off. Each returns when the robot reports the command done.
  The robot carries out module and homing commands one after another, so a setpoint or a shake can wait
  in its queue while the module still reads idle: `stop()` looks at that queue (`GET /commands`) too, and
  sends the switch-off whenever such a command is queued or running.
  While a protocol run is active the robot refuses these commands; `stop()` then raises, and the run must
  be stopped through the robot device.
* **Nothing here is a safety function.** The software stop needs a working network, a responsive robot
  server and an idle command queue. The Flex's E-stop button and the robot's power switch are the safety
  functions.
* `stop()` returns normally when nothing can be moving: no run, or a run that never started.

## When the robot does not answer

A request that got no answer may still have reached the robot. labmux then raises an error that says
**"the outcome is unknown"** (code `outcome_unknown`, labmux's `OutcomeUnknownError`), names the
property to read (`run_status`, `target_temperature_c`, `shaking_speed_rpm`, `programs`...) and **does
not send the request again**: a second play, upload or setpoint could do something twice. Under a lab
the device is then out of service until an operator has looked at the robot and reconnected it. The same holds when the robot's web front end (nginx) answers 502 or
504 for its API, and when a command was accepted but the robot stops answering while it is polled.

A run is never left going without anyone following it. If the play request goes unanswered, or three
status reads in a row fail during a run ("lost track of run"), `start_program` asks the robot to stop
the run (the lab itself calls `stop()` only for cancelled or timed-out jobs, not for failed ones) and
the error says whether the robot confirmed the stop; if it did not, the hint sends a person to the
robot. Progress reads (`GET /runs/{id}/commands`) are only for the progress figure: when they fail the
run is followed all the same. A reply to `POST /runs` that names another protocol, or a run that is not
idle, is refused without pressing play.

`waitUntilComplete` is used with a one-second server-side limit (the API counts in milliseconds); a
command still running after that is polled, never posted again.

## Everything that comes back is treated as hostile

Protocol names, authors, descriptions, parameter texts, error texts and statuses are stripped of control
and formatting characters (including bidirectional overrides) and cut to a bounded length before they
reach a result, an error message or a description; the program description quotes the author's texts as
such. Identifiers (run, protocol, analysis, command, module ids) must match a strict pattern before they
are put into a URL. Numbers must be finite and plausible.

## Simulation

With `simulate: true`, each device gets its own `OpentronsEmulator` (of `robot_model`, Flex if unset),
and the real driver code runs against it. The robot's allowed programs found in `protocols_dir` are
already stored on the emulated robot. The three devices of one robot are simulated by **separate**
emulators, so a run on the emulated robot does not block the emulated modules. Set `time_scale` (for
example 1000) under the lab's `simulation:` section, or in a device's options, to make emulated runs
fast. The emulator reads a protocol's
`metadata` with `ast.literal_eval` and its behaviour from one comment line:

```python
# labmux-emulator: {"steps": 12, "door_at": 4, "fail_at": 9, "analysis": "ok", "parameters": []}
```

Emulator switches for behaviour that could not be checked against a robot (attributes of
`OpentronsEmulator`): `step_s`, `analysis_s`, `finish_s`, `stop_s`, `home_s`, `door_s` (timings);
`stop_hangs` (a stop that never completes); `door_resumes` (after the door closes, the run resumes by
itself instead of waiting paused); `require_auth` (access control: 401 on every non-GET request);
`health_status`, `served_version`; `estop`, `door_open`; `hang` and `lose_reply` (requests never
answered, or carried out and then never answered).

Run the tests:

```bash
.venv/bin/python -m pytest tests/test_driver_opentrons.py -q
```

## What was verified against what

| what | against | versions |
|---|---|---|
| everything in the test file | `OpentronsEmulator` through labmux's `EmulatedHttpTransport` | labmux at the time of writing, Python 3.13 |
| failed-command and error envelopes, module list, request bodies, `waitUntilComplete` parameters | JSON copied from the robot-server sources and integration tests | robot-server `v10.1.0` |
| endpoints, statuses, error ids | robot-server source reading by the researcher; a stub server checked with the `opentrons` package's own models | Flex 10.1.0, OT-2 26.6.0, `opentrons` 10.1.0 |
| a real OT-2 or Flex, a real `robot-server` | **nothing** | - |

## Not verified

Each of these is something the code relies on and that only a robot can confirm:

* that an idle current run (created, never played) blocks the creation of another run, and that the
  `stop` action is accepted for it (`start_program` cleans up a run whose play was refused that way);
* that `GET /runs?pageLength=1` carries `links.current.href` for the current run, also when it has ended;
* that a stopped run reaches `stopped` within a few seconds (`stop_wait_s`);
* that stateless `home` works on the OT-2 (it is in the allow-list of the Flex sources);
* that `GET /commands` lists queued and running stateless commands with their `params.moduleId` (used by
  the robot's `stop()` to detect a homing move, and by the modules' `stop()` to find a setpoint or shake
  still waiting in the robot's queue);
* that the robot carries out stateless commands one after another (the emulator does);
* that a 502 or 504 can come from the robot's nginx while robot-server carries the request out;
* what the robot does with a `stop` action for a run that was created and never played (the emulator
  stops it; `stop()` also accepts a run that stays idle, which cannot move anything);
* that `GET /runs/{id}/commands` `meta.totalLength` counts the steps done (used for progress only; for
  JSON protocols, whose steps are all queued at the start, the figure may run ahead);
* that `POST /protocols/{id}/analyses` with run-time parameter values returns the analysis summaries and
  that the newest one is the analysis of those values;
* that a stored protocol's `files[].role == "main"` names the uploaded file, and `createdAt` orders uploads;
* that a full analysis carries `runTimeParameters` with both `value` and `default` (a program is offered
  only if one of its newest 100 analyses was made with the default values);
* the Heater-Shaker's latch states and the error a refused shake or latch command produces (the emulator
  invents the error type names), and that `deactivateShaker` returns only once the plate is at rest;
* that the module ranges above are those of current hardware;
* the behaviour of robot software older than Flex 10.1.0 / OT-2 26.6.0, and of anything newer.

## Not supported yet

* Flex access control (login, tokens, audit notes);
* liquid handling step by step (maintenance runs), labware offsets, custom labware definitions;
* thermocycler, magnetic module, absorbance reader, Flex stacker and vacuum module;
* CSV run-time parameters; error recovery (`resume-from-recovery`) - left to a person at the robot;
* deleting protocols or runs from the robot; reading the deck layout (the API has no endpoint for it);
* a shared emulator for all devices of one robot in simulation;
* MQTT notifications (the drivers poll).
