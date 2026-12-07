# Concepts

This page explains the ideas labmux is built from, in the order they meet a request: the devices
and what they offer, how a request is judged and carried out, who decides, how things are stopped,
and the eleven tools a model sees. It is written for someone who will configure, extend or build on
labmux. The exact formats are in [specification.md](specification.md); the file that sets
everything up is described in [configuration.md](configuration.md); what labmux cannot protect
against is in [SAFETY.md](../SAFETY.md).

The command outputs on this page come from the simulated demo bench that `labmux init` writes
(see the [quickstart](quickstart.md)); the Python example builds a small lab of its own.

## Devices

A *device* is one instrument in one lab: the balance on bench 3, the left heater-shaker. It has

* an **id** that people, scripts and models use (`heater_shaker`): lower case, digits and
  underscores, at most 32 characters, starting with a letter, with no two underscores in a row and
  none at the end (`__` separates device and command in the per-device tools, `shaker_1__start_shaking`);
* a **driver**, the code that talks to the instrument (`sim.heater_shaker`,
  `mettler.sics_balance`);
* a **name** and **notes** for people and for the model: where it stands, what is loaded on it;
* a **state**: `disconnected`, `idle`, `busy` or `error`. `error` means the device is out of
  service until a person reconnects it, for example after a command whose outcome is unknown (in
  0.1 no front end reconnects a single device: restarting labmux connects every device as it
  starts; from Python, `Lab.connect_device`);
* the **maturity** of its driver: `simulated`, `experimental` (written from documentation, never
  run against the instrument), `community` (reported working by a lab) or `verified` (tested on
  hardware by the driver's maintainers). Every driver for a real instrument in labmux 0.1 is
  `experimental`; see [drivers/index.md](drivers/index.md).

`labmux describe` shows everything a device offers, without connecting it:

```bash
labmux describe heater_shaker
```

```text
heater_shaker  Heater-shaker  [simulated]
driver: sim.heater_shaker
  Microplate heater-shaker: holds one SBS-format plate in a clamp, heats it from 30 to 95 degC and shakes it orbitally at 200 to 3000 rpm. ...
notes: On the left bench beside the reader. Holds one 96-well plate; lock the clamp (lock_plate) before shaking.
capabilities: shaking, temperature_control, temperature_sensing

commands:
  lock_plate  (risk low)
      Close the plate clamp so that the labware cannot move.
  set_temperature  (risk low)
      Set the target temperature and start regulating towards it.
      temperature_c: number [degC], 30 to 70 degC
      risk rises to moderate: hot enough to burn skin (above 60 degC); the plate adapter can scald above 60 degC
  start_shaking  (risk low, long_running, cancellable)
      Start shaking at the given speed.
      speed_rpm: number [rpm], 200 to 3000 rpm
      duration_s: number [s], above 0 to 86400 s, optional (default null)
      risk rises to moderate: spill and labware-ejection hazard (above 2000 rpm)
  stop_shaking  (risk low, stop)
      Stop shaking and bring the platform to rest.
  ...

properties:
  plate_locked: boolean
      Whether the plate clamp is closed.
  ...
  temperature_c: number [degC]
      The temperature measured right now.
```

The same description, as JSON, is what a model receives from the `describe_device` tool. The
whole lab - every component above the drivers - works from these descriptions alone, which is why
it never needs to know what kind of instrument it is talking to.

## Capabilities

A *capability* is a set of commands and properties that means the same on every instrument that
offers it. `shaking` requires `start_shaking`, `stop_shaking` and the `shaking_speed_rpm` property
(a plate clamp, `lock_plate` and `unlock_plate`, is optional), whether the instrument is a heater-shaker, a plate reader with a shaking function or an
incubator. A model that has learned `shaking` can use every shaker; a script written for one works
with the next.

* labmux ships 32 capabilities, listed with every command and parameter in
  [capabilities.md](capabilities.md). Others can be added by plugins ([extending.md](extending.md)).
* Each member of a capability is either **required** (a device must implement it to claim the
  capability) or **optional**.
* A capability can **extend** another: `temperature_control` extends `temperature_sensing`, so
  every device that controls a temperature also reports one.
* A capability has a version, `major.minor` (all are `1.0` today).
* A driver claims a capability by inheriting from its class and implements a member by defining a
  method of the same name. Two capabilities that use one member name cannot be offered by the same
  device; the standard ones never do (a test checks it).

A device may also offer **device-specific** commands and properties that belong to no capability
(the SiLA 2 bridge, for example, publishes the features of the server it connects to). They follow
the same rules for names, units and risk.

## Commands and properties

A **property** is a value that can be read at any time without side effects: `temperature_c`,
`plate_locked`. Reading needs no approval and works during an emergency stop that was engaged
while the lab ran. A lab that *starts* with the stop engaged connects no device, so nothing can be
read until a person resets the stop (see [Stopping](#stopping)).

A **command** does something, or measures something that takes effort (`read_absorbance`). Each
command has:

* a **parameter schema** (JSON Schema): names, types, units, allowed ranges, defaults. Unknown
  parameters are refused; the schema a caller is shown is the schema every request is checked
  against, so "shown" and "enforced" cannot differ;
* a **risk** level (next section);
* **flags** that say how it runs: `long_running` (it may outlast a request; callers follow a job),
  `cancellable` (cancelling its job interrupts it), `idempotent` (repeating it changes nothing
  more), `allowed_while_busy` (it may run while another command runs on the device, such as a
  speed change during a run), and a time limit (`timeout_s`) where there is one;
* optionally **operator checks**: what the person who approves should verify with their own eyes
  ("The rotor is loaded symmetrically"), because software cannot.

Three kinds of command are special:

* A **stop command** (`stop_shaking`, `stop_spin`) only brings the instrument toward its safe
  state. It takes no parameters, has risk `low`, and is never held back - not by approvals, deny
  rules, rate limits, interlocks or an emergency stop.
* An **opt-in** command is switched off until the lab configuration switches it on for one device
  (`enable: [send_raw_command]`). The raw passthrough of `raw_command` is the one in the standard
  library.
* An **always-confirm** command asks a person every time; no standing approval covers it. Again
  the raw passthrough is the one in the standard library.

## Units

Every number carries its unit twice: in its **name**, as a suffix (`temperature_c`, `speed_rpm`,
`volume_ul`, `duration_s`), and in its schema as `x-unit` (`degC`, `rpm`, `uL`, `s`). The suffix is
what keeps a model from sending 310 (kelvin) where 37 (degrees Celsius) was meant; `x-unit` is what
programs read. Counts, indices and ratios are marked as having no unit (`cycle_count`,
`well_index`). The suffixes and the rules a capability must follow are listed in
[specification.md](specification.md#names-and-units).

## Limits: narrowing what a device accepts

A capability's ranges are wide on purpose, so that every instrument of the kind fits:
`temperature_control` accepts -273.15 to 3000 degC. Two parties narrow them:

1. the **driver**, to what its instrument can do (the simulated heater-shaker: 30 to 95 degC);
2. the **site**, in `lab.yaml`, to what this unit may do here. The demo bench limits
   `set_temperature` on the heater-shaker to 70 degC because the assay plates it takes warp above
   that.

Narrowing only goes one way. A limit wider than what the driver allows is an error, not a silent
no-op, and nothing in a configuration can widen a range or lower a risk. The narrowed range is what
`labmux describe` and `describe_device` show and what every request is checked against:

```bash
labmux call heater_shaker set_temperature temperature_c=95
```

```text
error: invalid parameters for heater_shaker.set_temperature: temperature_c = 95 is above the maximum of 70 degC
hint: 'labmux describe heater_shaker' lists the parameters of set_temperature with their units and ranges.
```

## Risk

Every command has a risk level: the worst plausible outcome of a *mistaken* call, not how likely a
mistake is.

| level | meaning | examples |
|---|---|---|
| `safe` | reads only; no physical effect | read a weight, read a barcode |
| `low` | a benign change that is trivially undone | tare a balance, lock a clamp, read a plate |
| `moderate` | can spoil a sample or an experiment, consume reagents or wear equipment | pipette, start a centrifuge run, heat above 60 degC |
| `high` | can injure a person, damage equipment or release something hazardous | spin above 6000 x g, heat above 150 degC, a raw instrument command |

Risk is decided where a command is defined, and it can be raised later, never lowered:

* an **escalation** raises the risk of one request when a parameter crosses a threshold
  (`start_shaking` above 2000 rpm becomes `moderate`). Capabilities, drivers and sites can add
  escalations;
* a driver's or a site's **risks** raise a command's base risk on one instrument.

The *effective risk* of a request is the highest of its base risk and every escalation that
applies. The lab's policy decides which effective risks wait for a person: by default `moderate`
and above (`safety.confirm_at`). A request that acts through an `experimental` driver on a real
instrument also waits for a person by default, whatever its risk (`supervise_experimental`); a
reading does not.

This Python script asks the lab how it would treat two requests, then runs one. It needs nothing
but labmux:

```python
import asyncio

from labmux import Lab

CONFIG = {
    "labmux": 1,
    "lab": {"name": "Example"},
    "devices": {
        "shaker": {
            "driver": "sim.heater_shaker",
            "limits": {"start_shaking": {"speed_rpm": {"max": 2500}}},
        }
    },
}


async def main() -> None:
    async with Lab.from_config(CONFIG) as lab:
        for rpm in (300, 2400):
            check = await lab.preflight("shaker", "start_shaking", {"speed_rpm": rpm})
            print(rpm, check.request.risk.label, check.needs_approval, list(check.decision.reasons))
        await lab.execute("shaker", "lock_plate", {})
        job = await lab.execute("shaker", "start_shaking", {"speed_rpm": 300})
        print(job.id.startswith("job-"), job.state.value)
        await lab.execute("shaker", "stop_shaking", {})


asyncio.run(main())
```

```text
300 low False []
2400 moderate True ['moderate risk', 'spill and labware-ejection hazard (above 2000 rpm)']
True succeeded
```

At 2400 rpm the request would wait for a person. A script has no one to ask, so `lab.execute`
would end that job as `denied` with the error `approval_unavailable`; the next sections say where
approvals come from.

## Requests and the safety pipeline

Every request to act - from a model, the console, the command line or a Python script - goes
through `Lab.submit` (one command) or `Lab.run_protocol` (a protocol, each of whose command steps
is put through the same checks). The steps run in the same order every time:

1. resolve the device and the command (an unknown name is refused, with suggestions);
2. check the parameters against the command's schema, limits included;
3. work out the effective risk;
4. run the safety rules: emergency stop, deny list, rate limits, interlocks, repeated requests,
   any rules a plugin adds, and finally the risk rule that decides whether a person must approve;
5. check that the device is connected and ask its driver's `precheck` whether the instrument is
   ready (a lid closed, a plate present);
6. ask a person, where the rules said so;
7. wait for the device (one action at a time per device), check once more what depends on the
   lab's state at that moment, and run the command;
8. write each of these steps to the audit log.

A refusal at any step means nothing was sent to the instrument, and the error says so. Calling a
driver directly (`await device.invoke(...)`) checks the parameters and skips everything else - the
safety rules, `precheck`, approvals, the device lock and the audit log; that is for driver
development and tests, never for anything a model drives. [SAFETY.md](../SAFETY.md) describes each step as a safety
officer needs to know it.

## Jobs

Every command runs as a **job**. Instruments are slow and people slower, so nothing assumes that a
command finishes within one request: the caller gets the job back at once or after a wait it
chooses, and follows it with its id.

| state | meaning |
|---|---|
| `pending_approval` | waiting for a person |
| `queued` | approved or needing no approval; waiting for the device |
| `running` | the command is running |
| `succeeded` | it ran to its end; the job holds the result |
| `failed` | it failed; `started` says whether it had begun, and so whether the instrument may have acted |
| `cancelled` | it was cancelled or ended by `stop_device` or the emergency stop (error code `cancelled`), or ended or withdrawn by the capability's stop command (error code `stopped`); a stopped command never returns a result |
| `denied` | a person said no, nobody answered in time, or nobody could be asked; nothing ran |

Cancelling a job withdraws it if it has not started. A running command is interrupted only if it is
`cancellable`; if it acts on the instrument, the lab then stops the device, and the job says whether
the device accepted the stop (parts that were moving may still be coming to rest). A command that
is not cancellable finishes, unless a stop ends it.

## Approvals

An approval is a person's yes to one request (or one protocol) exactly as shown: the device, the
command, every parameter with its unit and range, the effective risk with the reasons, the
operator checks and the job's timing. Approvals come only from people, over channels a model
cannot write to:

* the terminal: `labmux chat` and `labmux call` ask at the prompt ([chat.md](chat.md));
* the operator console in the browser, `labmux serve` ([operator-console.md](operator-console.md));
* a dialog that an MCP client shows (an *elicitation*). labmux cannot tell whether a person
  answered such a dialog, so it accepts those answers only up to `client_approval_max_risk`
  (default `moderate`); riskier requests wait for the console ([mcp.md](mcp.md#approvals)).

No tool has an "approved" argument, and nothing in labmux approves its own requests. Silence is a
no: a request nobody answers within `approval_timeout_s` (300 s by default) is denied. After a
person declines, the same session's requests for that command on that device are refused without
asking again for `denial_cooldown_s` (60 s), whatever their parameters, so that a model cannot
wear a person down by rephrasing.

A **standing approval** (`safety.allow` in `lab.yaml`) is a person's yes given in advance and in
writing: for a device and a command (wildcards allowed), up to a risk level, within parameter
bounds, until a date. It is the setting meant for letting routine requests through without a
prompt, and it is visible to everyone who reads the file. (Raising `confirm_at`, writing
`confirm_at: never`, or switching off `supervise_experimental` or `confirm_simulated` also asks
fewer questions, for every request at once; [configuration.md](configuration.md#the-safety-policy)
lists them.) [configuration.md](configuration.md#standing-approvals) has worked
examples.

## Stopping

Three ways to stop are open to everyone, models included, and need no approval:

* a **stop command** of the instrument's capability (`stop_shaking`). Once the device has accepted
  it, it also withdraws the commands of that capability on the device that are queued and have not
  started yet (they end `cancelled`, error code `stopped`); requests that wait for a person's
  approval are left alone;
* **`stop_device`**: cancels every job that uses the device and tells the driver to bring the
  instrument to its safe state; the rest of the lab keeps working;
* the **emergency stop**: cancels every job, stops every device and *latches*: until a person
  resets it, the lab refuses every command that acts (readings still work). The latch is written
  to the state directory, so a restart comes up stopped - and connects no device, because
  connecting initialises an instrument, which can make it move; until the reset, nothing can be
  read from them either. A model cannot reset it; a person does, with `labmux estop reset` at a
  terminal, `/reset` in the chat, or in the console. The reset connects the devices that were held
  back; before the person confirms, each of the three lists them with what each driver declares
  its connecting does (`connect_effects`).

Stop commands, `stop_device` and the emergency stop also reach a device in its error state, which
refuses every other command (its properties can still be read). When every device accepted the emergency stop, its summary says so and
adds that parts that were moving may still be coming to rest: accepting a stop is not the same as
being at rest.

What "safe state" means is up to each driver: a heater switches off, a centrifuge brakes with its
lid locked, an incubator keeps its setpoint. The stop is software: it travels over the same
connection as every other command, and it does not replace an instrument's own emergency stop.
[SAFETY.md](../SAFETY.md) lists what it does per kind of instrument and what it cannot do.

## Protocols

A **protocol** is a list of steps run in order as one job: device commands, fixed waits
(`wait_s`), waits for a property to reach a value (`wait_until`) and readings (`read`). Every step
is checked before anything runs, and a person approves the whole plan once - with each step, its
risk and the plan's earliest and latest duration in front of them - instead of thirty prompts in a
row, which teach people to click "yes" without reading. Execution stops at the first step that
fails; the steps that ran are not undone.

The checks that look at what a session did before apply to steps too. A step that repeats an
action the session ran a moment ago is flagged for a person when the plan is checked, and checked
again when its turn comes; a person's "no" to a command reaches the steps of plans made before it.
A plan that repeats one of its own acting steps needs a person once, also under standing
approvals: a standing approval bounds each step, never the sum of what a plan does.

There is no branching and no data flow between steps, on purpose: a protocol is a plan a person
can read from top to bottom. For anything conditional, the caller looks at the results and submits
the next protocol. The step format is in
[specification.md](specification.md#protocols).

## The eleven tools

A model does not get one tool per instrument. Whatever is on the bench, it gets the same eleven:

| tool | what it does |
|---|---|
| `list_devices` | every device with its capabilities, commands, properties, state and notes |
| `describe_device` | one device's full interface: schemas, units, ranges, risks |
| `read_properties` | current values; no side effects, no approval |
| `execute_command` | one command through the pipeline; `dry_run` checks without running or asking |
| `run_protocol` | several steps checked together and approved once |
| `get_job` | a job's status and result, optionally waiting for it |
| `cancel_job` | withdraw or interrupt a job |
| `get_lab_status` | emergency stop, device states, running jobs, pending approvals |
| `wait` | pause, optionally until a property meets a condition |
| `stop_device` | stop one device; never refused |
| `emergency_stop` | stop everything and latch; never refused |

Instruments are *data* the model looks up, not tools. That keeps the interface the same from lab
to lab, so a model learns it once; it costs no more context for a hundred instruments than for
one; and adding an instrument changes no tool definition. Approving and resetting are
deliberately missing from the list. `labmux mcp`, `labmux serve --mcp` and the built-in chat hand
out exactly these tools; a Python program can additionally offer one typed tool per device command
(`Toolset(lab, expanded=True)`, named `<device>__<command>`), which suits small labs.
[specification.md](specification.md#the-tool-contract) gives the arguments and results.

## One process owns a lab

A lab - the devices of one `lab.yaml` and its state directory - is operated by one process at a
time. From the moment it starts until it closes, that process holds a lock on
`<state_dir>/lab.lock`, and a second process on the same lab is refused (here `labmux call` while
`labmux serve --port 8799` runs):

```text
error: this lab is already being operated by another labmux process (pid 31291; lock file .../.labmux/lab.lock)
hint: That process hosts the operator console at http://127.0.0.1:8799/ - 'labmux console' opens it (and 'labmux estop' reaches it). MCP clients connect to its /mcp endpoint if it was started with 'labmux serve --mcp'.
```

So while `labmux serve` runs, `labmux call` and `labmux read` on the same lab are refused; the
chat, the console and MCP clients share the one process instead ([faq.md](faq.md)). `labmux estop`
and `labmux console` reach the running process through its console. One process means one place
where approvals are decided, one job table, one emergency stop and one writer of the audit log.

Each command-line call that operates the lab (`labmux call`, `labmux read`) is a process of its
own, which starts the lab, does its work and closes it. Closing cancels jobs and stops no device:
a heater that `labmux call` set to 37 degC is not switched off when the command returns. A simulated
device starts from its initial state in every such process: what one `labmux call` did to a
simulated heater-shaker is not seen by the next.

## Simulation

Every device can run without hardware:

* the `sim.*` drivers are simulated instruments, from a balance to an HPLC;
* `simulate: true` on a device (or `--simulate` for the whole lab) replaces a real driver by its
  simulation. Where the driver has a protocol emulator, the driver's own code runs against it,
  parsing included; otherwise a *generic twin* built from the driver's capabilities stands in.
  A twin knows only what the driver's class publishes;
* `labmux check` runs every driver's conformance checks against its simulation.

Whether a device is simulated follows from how labmux built it, never from what its driver class
says: only a simulator without a transport may declare the maturity `simulated`, and any other
class that tries is refused when it is defined. `labmux devices` shows what stands in for a real
driver (`[simulated by its emulator, experimental driver]`, `[simulated by a generic twin,
experimental driver]`).

Simulated instruments do not share samples: what the simulated liquid handler pipettes is not what
the simulated plate reader reads. A simulated run goes through the same pipeline, approvals
included (`confirm_simulated`), and with `--simulate` keeps its state apart from the real lab's.

## The audit log

Every request, refusal, approval, start, result, stop and reset is appended to
`<state_dir>/audit.jsonl`. Each record carries the hash of the one before it, so a changed or
removed record breaks the chain, and anchors written to a second file let a shortened log be
detected; `labmux audit verify` checks both. A request that cannot be recorded is not carried out;
the one exception is a stop, which goes ahead even when its record cannot be written.
What the log can and cannot prove is in [SAFETY.md](../SAFETY.md).

## Where next

* [configuration.md](configuration.md): every key of `lab.yaml`.
* [specification.md](specification.md): the formats, rules and contracts in full.
* [capabilities.md](capabilities.md): the 32 capabilities.
* [writing-drivers.md](writing-drivers.md) and [extending.md](extending.md): adding instruments and
  plugins.
