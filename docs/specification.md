# The labmux standard

This page states the standard that labmux 0.1 implements: the data model with its JSON shapes, the
rules for names, units and risk, how commands behave when they run and when they are stopped, the
contract of the eleven model-facing tools, versioning, and what conformance means. It is written
for someone who implements a driver, a capability, a client or another implementation of the same
interface. [concepts.md](concepts.md) introduces the terms; this page assumes them.

Where this page and the code disagree, the code is right and this page has a defect. Each rule
below names where it is enforced.

## The documents

`labmux spec` exports the standard as JSON documents:

```bash
labmux spec --out spec/
```

```text
Wrote 36 documents to spec (index: spec/index.json).
```

| file | content |
|---|---|
| `index.json` | `labmux` and `spec_version` (both `"1"`), `generator` (`"labmux 0.1.0"`), the capability ids and the list of documents |
| `capabilities/<id>.json` | one capability: the format under [Capabilities](#capabilities) |
| `tools.json` | the eleven tools: name, title, description, input schema and the hints `read_only`, `destructive`, `idempotent` |
| `config.schema.json` | the JSON Schema of `lab.yaml` ([configuration.md](configuration.md)) |
| `driver.schema.json` | the JSON Schema of a declarative driver file ([declarative-drivers.md](declarative-drivers.md)) |

`labmux spec CAPABILITY` prints one capability as text, and `labmux spec CAPABILITY --json` as
JSON. [capabilities.md](capabilities.md) is the same content as a page.

## Data model

### Capabilities

A capability document (`CapabilitySpec.to_dict()` in `labmux.model`):

```json
{
  "labmux": "1",
  "id": "weighing",
  "version": "1.0",
  "title": "Weighing",
  "description": "Read a balance and manage its tare and zero. ...",
  "extends": [],
  "required": ["read_weight", "tare", "weight_g", "zero"],
  "commands": {"read_weight": {"...": "a command, below"}},
  "properties": {"weight_g": {"...": "a property, below"}}
}
```

* `id`: snake_case, at most 48 characters (`^[a-z][a-z0-9_]{0,47}$`). Third-party capabilities use
  a prefix their author owns (`acme_plasma_etching`).
* `version`: `major.minor` (see [Versioning](#versioning)).
* `extends`: ids of the capabilities this one builds on; a device that offers it offers those too.
  A capability cannot declare a member that a capability it extends declares already.
* `required`: names of the commands and properties a device must implement to claim the
  capability. Every other member is optional.
* `commands` and `properties` are keyed by name and sorted.

### Commands

A command (`CommandSpec.to_dict()`); keys after `result` appear only when they apply:

```json
{
  "description": "Start shaking at the given speed. ...",
  "capability": "shaking",
  "risk": "low",
  "long_running": true,
  "cancellable": true,
  "idempotent": false,
  "params": {
    "type": "object",
    "properties": {
      "speed_rpm": {"type": "number", "exclusiveMinimum": 0, "maximum": 3000, "minimum": 200,
                    "x-unit": "rpm", "description": "Shaking speed. [rpm]"},
      "duration_s": {"anyOf": [{"type": "number", "exclusiveMinimum": 0, "maximum": 86400}, {"type": "null"}],
                     "default": null, "x-unit": "s",
                     "description": "Shake for this long, then stop. Omit to shake until stop_shaking. [s]"}
    },
    "required": ["speed_rpm"],
    "additionalProperties": false
  },
  "result": null,
  "escalations": [{"param": "speed_rpm", "risk": "moderate", "above": 2000,
                   "reason": "spill and labware-ejection hazard (above 2000 rpm)"}]
}
```

(`describe_device` for the simulated heater-shaker, shortened; `minimum: 200` is that driver's
narrowing of the capability's range.)

| key | meaning |
|---|---|
| `description` | what the command does; the only documentation a caller or a model sees |
| `capability` | the capability that defines it; `null` for a device-specific command |
| `risk` | `safe`, `low`, `moderate` or `high` (see [Risk](#risk)) |
| `long_running` | may outlast a request; callers should expect to follow a job |
| `cancellable` | cancelling its job interrupts it (the `@command` decorator defaults it to `long_running`) |
| `idempotent` | repeating it with the same parameters changes nothing more |
| `params` | JSON Schema (draft 2020-12) of the parameters, as narrowed for this device |
| `result` | JSON Schema of the result, or `null` when the command returns nothing |
| `constraints` | rules tying optional parameters together: `{"exactly_one_of": [...]}`, `{"at_most_one_of": [...]}`, `{"at_least_one_of": [...]}`. A parameter counts as given when present and not `null` |
| `escalations` | `{param, risk, above \| below \| equals, reason?}`: the risk rises to `risk` when the parameter crosses the threshold. Entries that differ only in their reason (a capability's and a driver's reason for the same threshold) are listed once, with the reasons joined by `; ` |
| `opt_in` | `true`: switched off until the lab configuration enables it (`enable:`) |
| `read_only` | `true`: risk `safe` and no escalations, so no call of it can act |
| `stop` | `true`: a stop command (see [Stop commands](#stop-commands)) |
| `always_confirm` | `true`: a person is asked every time; no standing approval covers it |
| `checks` | what the approver should verify in person |
| `allowed_while_busy` | `true`: may run while another command runs on the device |
| `timeout_s` | upper bound on execution time, enforced by the lab |

Every command, however it is created (the `@command` decorator, `Device.add_command`, a
declarative driver, a bridge), checks itself when it is created (`CommandSpec.__post_init__`), and
a violation is a `ConfigurationError`:

* the name is snake_case and at most 48 characters;
* the description is not empty;
* `params` is an object schema with `"additionalProperties": false`: an undeclared parameter is
  refused, never passed on;
* its `required`, if present, is a list of the names of declared parameters;
* every escalation and constraint names a declared parameter;
* `timeout_s`, if given, is a positive number;
* a stop command has risk `low`, takes no parameters, has no escalations and is neither
  `always_confirm` nor `opt_in`;
* a command with risk `safe` has neither `always_confirm` nor `checks` (nobody is asked about a
  reading, so nobody would see them).

Wherever an escalation is declared (the decorator, `add_command`, a driver's or a site's
`escalations`), it must be able to fire: its threshold lies inside the parameter's range, and
`above` and `below` compare a number with a number. A device refuses a command or property whose
name every device uses for itself (`labmux.device.RESERVED_NAMES`: `stop`, `state`, `read`,
`invoke` and every other public attribute of `Device`). The `@command` decorator also refuses a
default that its own parameter does not accept, and a parameter in a constraint that is not
optional with the default `None`.

### Properties

```json
{
  "description": "The temperature measured right now.",
  "capability": "temperature_sensing",
  "schema": {"type": "number", "x-unit": "degC"},
  "unit": "degC"
}
```

`unit` is present when the value has a unit. Reading a property has no side effects on the
instrument or the sample; anything that moves, measures with effort or consumes is a command.

### Devices

`describe_device` returns a device descriptor (`DeviceDescriptor.to_dict()`) plus the device's
current `state`:

| key | meaning |
|---|---|
| `labmux` | `"1"`, the descriptor format |
| `id`, `name` | the id from the configuration (`^[a-z][a-z0-9_]{0,31}$`, with no `__` and no `_` at the end) and a name for people |
| `driver`, `vendor`, `model` | `driver`: the name the configuration used to find the driver (a registry name, `module:Class` or a file path); `vendor` and `model`: what the driver says it drives |
| `declared_driver` | only when it differs from `driver`: the name the driver class gives itself (`newera.ne1000` for a device configured as `labmux.drivers.newera:Ne1000SyringePump`) |
| `maturity` | `simulated`, `experimental`, `community` or `verified`. `simulated` is reserved for labmux's own simulators (subclasses of `labmux.sim.SimDevice` without a transport); any other class that declares it is refused when it is defined |
| `simulated` | `true` when no hardware is behind the device. It follows from how the device was built (`simulate: true`, `--simulate`, a simulator), never from the maturity the class declares |
| `connect_effects` | only when the driver declares it: one sentence on what connecting does to the instrument beyond identifying it and reading it (writing settings, homing). `labmux check --connect` shows it before it asks for confirmation |
| `connection` | only in `describe_device`, and only for a device that is not connected because the lab started with the emergency stop engaged: `"not connected: the emergency stop is engaged"` |
| `stands_in_for` | only for a simulated device: `{driver, maturity, by}`, the driver the configuration names, that driver's maturity, and what runs in its place (`emulator`: the driver's own code against an emulated instrument; `twin`: a generic stand-in built from its capabilities; `driver`: the driver simulates itself) |
| `description` | the driver's description of the instrument |
| `notes` | the operator's notes from the configuration, and sentences labmux adds (a limit that removed a default) |
| `capabilities` | `{capability id: version}` |
| `commands`, `properties` | keyed by name, as above, narrowed for this device |
| `state` | `disconnected`, `idle`, `busy` or `error` |

`list_devices` returns a summary of every device:

```json
{
  "lab": "Probe",
  "description": "",
  "emergency_stop": {"engaged": false, "persistent": false},
  "devices": [
    {"id": "shaker", "name": "shaker", "state": "idle",
     "capabilities": ["shaking", "temperature_control", "temperature_sensing"],
     "commands": ["lock_plate", "set_temperature", "start_shaking", "stop_shaking", "stop_temperature_control", "unlock_plate"],
     "properties": ["plate_locked", "shaking_speed_rpm", "target_temperature_c", "temperature_c"],
     "driver": "sim.heater_shaker", "maturity": "simulated", "simulated": true,
     "stands_in_for": {"driver": "sim.heater_shaker", "maturity": "simulated", "by": "driver"}}
  ],
  "simulated": "Every device in this lab is simulated; nothing touches real hardware. Simulated time runs 100x faster than real time."
}
```

## Names and units

Names of capabilities, commands, properties and parameters are snake_case. Every number carries
its unit in its name, as a suffix, and in its schema, as `x-unit` (`labmux.units`). A suffix
implies a unit; the longest matching suffix wins (`flow_rate_ml_min` is `mL/min`, not `min`):

| suffix | unit | UCUM | suffix | unit | UCUM | suffix | unit | UCUM |
|---|---|---|---|---|---|---|---|---|
| `_c` | `degC` | `Cel` | `_k` | `K` | `K` | `_c_s` | `degC/s` | `Cel/s` |
| `_c_min` | `degC/min` | `Cel/min` | `_ms` | `ms` | `ms` | `_s` | `s` | `s` |
| `_min` | `min` | `min` | `_h` | `h` | `h` | `_rpm` | `rpm` | `{rpm}` |
| `_xg` | `xg` | `[g]` | `_hz` | `Hz` | `Hz` | `_khz` | `kHz` | `kHz` |
| `_nl` | `nL` | `nL` | `_ul` | `uL` | `uL` | `_ml` | `mL` | `mL` |
| `_l` | `L` | `L` | `_ul_s` | `uL/s` | `uL/s` | `_ul_min` | `uL/min` | `uL/min` |
| `_ml_s` | `mL/s` | `mL/s` | `_ml_min` | `mL/min` | `mL/min` | `_l_min` | `L/min` | `L/min` |
| `_sccm` | `sccm` | `{sccm}` | `_ug` | `ug` | `ug` | `_mg` | `mg` | `mg` |
| `_g` | `g` | `g` | `_kg` | `kg` | `kg` | `_nm` | `nm` | `nm` |
| `_um` | `um` | `um` | `_mm` | `mm` | `mm` | `_cm` | `cm` | `cm` |
| `_m` | `m` | `m` | `_mm_s` | `mm/s` | `mm/s` | `_deg` | `deg` | `deg` |
| `_px` | `px` | `{pixel}` | `_pa` | `Pa` | `Pa` | `_kpa` | `kPa` | `kPa` |
| `_mbar` | `mbar` | `mbar` | `_bar` | `bar` | `bar` | `_psi` | `psi` | `[psi]` |
| `_mbar_s` | `mbar/s` | `mbar/s` | `_uv` | `uV` | `uV` | `_mv` | `mV` | `mV` |
| `_v` | `V` | `V` | `_ua` | `uA` | `uA` | `_ma` | `mA` | `mA` |
| `_a` | `A` | `A` | `_w` | `W` | `W` | `_ohm` | `ohm` | `Ohm` |
| `_us_cm` | `uS/cm` | `uS/cm` | `_ms_cm` | `mS/cm` | `mS/cm` | `_per_cm` | `1/cm` | `/cm` |
| `_ph` | `pH` | `[pH]` | `_au` | `AU` | `{AU}` | `_rfu` | `RFU` | `{RFU}` |
| `_rlu` | `RLU` | `{RLU}` | `_pct` | `%` | `%` | `_ppm` | `ppm` | `[ppm]` |
| `_mm_hg` | `mmHg` | `mm[Hg]` | | | | | | |

Names ending in `_count`, `_index`, `_ratio`, `_factor`, `_gain` or `_format` are dimensionless:
`x-unit` is `"1"`. A number with no unit-bearing name declares its unit with `Q("<unit>")`, or
`Q("1")` if it has none. labmux appends the unit to a value's description (`"Shaking speed.
[rpm]"`), so that it is visible wherever the description is shown. Lists and maps of numbers carry
the unit of their elements.

The lint (`labmux.lint`: `lint_capability`, `lint_library`, `lint_device`, `lint_command`,
`lint_property`, `lint_driver_capabilities`) holds capabilities and driver-defined members to these
rules. The standard library passes it with no findings (a test). A capability that a plugin or a
site brings along is linted against the standard library (`lint_capability(cap,
library=STANDARD)`, which `lint_driver_capabilities` runs for every non-standard capability of a
driver class) when a lab is built and when a driver is checked (`check_driver`,
`labmux check --driver`): an error refuses every device whose driver implements that capability,
and so the lab; a warning becomes a lab warning `capability lint: warning: ...`.

Errors (a rule of the standard is broken):

* a number without a unit (no unit suffix and no `x-unit`), in parameters, results and properties;
* a name whose suffix implies one unit while `x-unit` says another;
* a capability member whose name is an attribute of `Device`;
* a capability with a `start_...` command and no stop command;
* two capabilities in one library that define the same member name, or the same id; for a
  capability linted against a library, a member that a library capability also defines, or the id
  of a library capability.

Warnings (advice):

* a parameter without a description;
* a choice (`enum` value) that is not lower_snake_case;
* a read-only command that returns nothing;
* a command named `stop_...` that is not declared a stop command;
* a command that takes `duration_s` but is not `long_running`;
* a high-risk command with no operator `checks`, no `always_confirm` and no escalations;
* an escalation on one of the alternatives of a constraint (`exactly_one_of`, `at_most_one_of`)
  that the other alternatives do not have: a request given as another alternative is not raised;
* one parameter name with different types in two capabilities;
* for drivers (`lint_device`): a device-specific member with the name of a standard member, and a
  `start_...` command on a driver with no stop command.

## Risk

The four levels are ordered `safe` < `low` < `moderate` < `high`; each describes the worst
plausible outcome of a mistaken call ([concepts.md](concepts.md#risk) has the definitions).

* **Effective risk.** The risk of one request is the highest of the command's risk and the risk of
  every escalation whose condition holds for the request's parameters (`CommandSpec.effective_risk`).
  `above` and `below` compare numbers only; `equals` compares any value.
* **Raise only.** A driver (`risks`, `escalations`) and a site (`risks:`, `escalations:` in
  `lab.yaml`) can raise risk, never lower it; lowering is a `ConfigurationError`. The risk of a stop
  command cannot be changed, and it cannot get escalations.
* **Read-only requests.** A request is treated as a reading only if the command's risk is `safe`
  and its effective risk is `safe` too (`CommandRequest.read_only`). A reading needs no approval,
  does not take the device to itself, does not count against the action rate limit and is not
  checked for repeats. Read-only commands have a much higher limit of their own
  (`max_readings_per_minute` and `max_readings_per_minute_per_session`,
  [configuration.md](configuration.md#the-safety-policy)), because each is written to the audit
  log; `read_properties` writes no record and is not counted. A reading runs during an emergency
  stop engaged while the lab runs; a lab that starts with the stop engaged connects no device, so
  nothing can be read until an operator resets the stop. A `safe` command whose parameters
  escalate it is treated as the action its effective risk says it is.
* **Approval.** A request needs a person's approval when its effective risk is at or above the
  policy's `confirm_at` (default `moderate`), when it acts through an `experimental` driver on a real
  instrument and `supervise_experimental` is on, when its command is `always_confirm`, or when it
  repeats an identical non-idempotent action of the same session within `duplicate_window_s`.
  Standing approvals cover the first two, not the last two. The repeat check also holds for the
  steps of a protocol ([Protocols](#protocols)).
* **Who may approve.** An approval from a channel labmux controls (its terminal prompts, its
  console) covers any risk. An approval from a client-attested channel (an MCP client's dialog)
  covers requests up to `client_approval_max_risk` (default `moderate`); riskier ones wait for the
  console.

## Narrowing

A driver (class attribute `limits`) and a site (`limits:` per device) narrow a command's top-level
parameters with `min`, `max` and `allowed` (`labmux.schema.narrow_params`, strict):

* a limit can only narrow. A `min` or `max` looser than the bound in force is a `ConfigurationError`
  that names both bounds; so is a limit on an unknown parameter, `min`/`max` on a parameter that is
  not a number, values in `allowed` that the parameter does not accept, and limits that leave no
  value;
* `allowed` on a list parameter applies to its elements;
* an optional parameter stays optional when its values are narrowed: `null` (not set) is still
  accepted;
* a default that the narrowed parameter no longer accepts is removed, and the parameter becomes
  required; the device's `notes` say so;
* only top-level parameters can be narrowed. Fields nested inside a parameter (the stages of a
  thermal profile) keep the capability's ranges; a driver checks them in `precheck`;
* a site limit on one of the alternatives of a constraint (`exactly_one_of`, `at_most_one_of`) is
  refused unless every other alternative the device offers is limited too: a spin may be given as
  `speed_rpm` or as `rcf_xg`, and a limit on one would not hold a request given as the other. For
  `at_most_one_of`, where a request may give none of them, such a limit is refused altogether
  (`start_pumping` with neither `volume_ml` nor `duration_s` runs until it is stopped): raise the
  command's risk with `risks:` instead. A site escalation on an alternative is held to the same
  rule: every other alternative needs an escalation to at least the same risk in the same block.
  labmux does not convert between alternatives - a speed and a relative centrifugal force are
  related through the rotor radius, which only the driver knows - so each threshold is a bound of
  its own.

A driver can also remove optional parameters its instrument does not have (`unsupported_params`);
they disappear from the published schema. The narrowed schema is published and is the schema every
request is validated against. A device's description (`describe_device`, `labmux describe`) leaves
out an escalation whose threshold the device's limits put out of reach; the capability's own
specification (`labmux spec`) lists them all.

## Execution

### Requests

`Lab.submit` is the way to act on an instrument with one command; `Lab.run_protocol` puts each
command step of a protocol through the same checks (below, [Protocols](#protocols)). It resolves the
device and command, validates the parameters, works out the effective risk, runs the safety rules
(in this order: emergency stop, deny list, rate limit, interlocks, repeat, rules from plugins, risk;
the first refusal wins), checks that the device is connected and calls the driver's `precheck`, asks
for approval where needed, waits for the device, checks again what depends on the moment
(state-dependent rules, `precheck`), and runs the command as a job, recording each step in the audit
log. Stop commands skip the safety rules and `precheck` entirely. A safety rule or a `precheck` that
changes the parameters it was given is a defect: the request is refused (`safety_violation`, with
`details.rule` or `details.check` naming it) and nothing is sent.

A request carries a context (`labmux.context.CallContext`): `actor`, `source`, `session_id`, an
optional `request_id` and an optional approval channel. A second request of the same session with
the same `request_id` within `request_id_ttl_s` (3600 s) returns the first request's job instead
of acting twice; the same id for a different request is refused. The built-in agent
(`labmux chat`, the console's chat) uses the model's tool-call id; the MCP server gives every tool
call a fresh id of its own.

"The same session" means the same owner: `session:<id>` for a context with a `session_id`, else
`actor:<name>` (`RequestHistory.owner`). Request ids, repeats, declined requests, the budgets, the
refusal brake and whose jobs a caller may cancel all key on it, so an actor whose name is spelled
like another caller's session id is not that session.

### Jobs

A job snapshot (`Job.snapshot()`), as tools return it:

```json
{
  "job_id": "job-18d255e0",
  "kind": "command",
  "status": "succeeded",
  "finished": true,
  "device_id": "shaker",
  "command": "start_shaking",
  "params": {"speed_rpm": 500.0, "duration_s": null},
  "risk": "low",
  "result": null,
  "elapsed_s": 0.0
}
```

`status` is one of `pending_approval`, `queued`, `running`, `succeeded`, `failed`, `cancelled`,
`denied`; the last four are final. Other keys, when they apply: `title` (a protocol's name),
`progress` (0 to 1), `message` (for a queued command, what it waits for: "waiting for <device>:
<job> (<command>) holds it - wait for it or cancel it"), `result` (only when `succeeded`), `error` (an error object, below)
with `started` (whether the command had begun, and so whether the instrument may have acted),
`approval_id` (while `pending_approval`), `steps` (a protocol's step records), `cancellable`
(while unfinished). `params` are the resolved parameters: defaults filled in, integers in number
parameters written as floats.

`elapsed_s` is present once the job has started and is the time since it started; before that the
snapshot has `waiting_s`, the time since the job was created (waiting for approval or for the
device). `Job.snapshot()` gives real seconds; the tools give lab seconds, which in a simulated lab
that runs faster than real time are more (the same holds for the `elapsed_s` of protocol steps).

### Stop commands

A stop command only moves the instrument toward its safe state. It is never held back: no
approval, no deny rule, no rate limit, no interlock, not the emergency-stop latch, not a busy
device, not a device in the `error` state, and `precheck` is not called for it. It cannot reach a
device that is not connected: one that is disconnected, or that labmux has not connected because
the lab started with the emergency stop engaged.

* A stop command does not wait for a slow process to end. Where coming to rest takes long, a
  property says when it is reached: `stop_spin` starts braking and returns at once, and
  `rotor_at_rest` turns true later (the centrifugation capability's description).
* When a stop command succeeds while a command *of the same capability* runs on the device, the lab
  ends that command's job as `cancelled`, with error code `stopped` and the reason
  `<device>.<command> was stopped by <stop command> (job <id>)`, and does not stop the device once
  more for it. Jobs of other capabilities are left alone; a driver's own capability-less commands
  count as one group.
* The same stop also withdraws the single commands of that group that wait for the device and have
  not started (`queued`): their jobs end as `cancelled`, code `stopped`, reason
  `<device>.<command> was stopped by <stop command> (job <id>) before it started`. A job that waits
  for a person's approval is left alone.

### Commands that are stopped, cancelled or fail

These rules hold for every driver; the capabilities' descriptions rely on them.

* **A command ended early by a stop never returns a result.** The stop may be the capability's stop
  command, `Device.stop()` (from `stop_device`, a cancellation or a time limit), an emergency stop
  or the stop key on the instrument. Under a lab its job ends as `cancelled`. Where the lab
  interrupts the command as a task, the driver lets `asyncio.CancelledError` pass. Where the command
  notices the stop itself (a status poll reads "stopped"), it raises
  `labmux.errors.CommandStoppedError` (code `stopped`); a driver used without a lab ends such a
  command with a `DeviceError` that says so.
* **A command that fails after it started something stops what it started** (a `try`/`finally` in
  the driver). The lab calls `Device.stop()` when a command that acts is cancelled or exceeds its
  time limit, not when the command fails by itself.
* **`Device.stop()`** brings the instrument to its safe state as fast as is safe. It may be called
  twice in a row, twice at the same time, and right after an interrupted exchange; it must not raise
  when the instrument is idle, and must not wait for the instrument to finish. The lab gives it
  `stop_timeout_s` (default 10 s); a stop that raises or does not return in time counts as not
  confirmed, and after a command that was cut short the device is then taken out of service
  (state `error`) until an operator reconnects it.
* **`precheck(command, params)`** runs when a request is submitted, before anyone is asked to
  approve, and again right before the command runs. It must be cheap, free of side effects and give
  the same answer when asked twice about the same state. It raises `InterlockError` to refuse. It is
  never called for stop commands.
* **A time-out of a command that acts** is reported with code `timeout`, not retryable, and
  `details.outcome: "unknown"`: the instrument may have acted. A driver that lost the answer to a
  command after sending it raises `OutcomeUnknownError` (`outcome_unknown`); the device then goes to
  state `error` until an operator has checked and reconnected it.
* **Closing a lab** (`Lab.close()`, ending a front end) cancels jobs and stops no device. New
  requests are refused while it closes (`shutting_down`); stops still work until the devices are
  disconnected.

### Results

A command's result must match its declared result schema; a result that does not is a
`DriverError` (`driver_error`). Result types allow more than they declare: a driver may return
fields of its own next to the capability's, and they reach the caller unchanged. To type such a
method for `mypy --strict`, declare the driver's result as a `TypedDict` that extends the
capability's result type and decorate it with `labmux.capability.result_type`. `describe_device`
shows the capability's result schema, not the driver's extra fields. Non-finite numbers (`NaN`,
infinity) in results and readings become `null`.

## The tool contract

The eleven tools are defined in `labmux.tools.Toolset` and exported in `tools.json`. Every tool
returns a JSON object and an error flag; a tool never raises. Every input schema is an object that
accepts no undeclared argument.

| tool | arguments | returns |
|---|---|---|
| `list_devices` | none | the summary under [Devices](#devices) |
| `describe_device` | `device_id` | a device descriptor with `state` (and `connection`, see [Devices](#devices)) |
| `read_properties` | `device_id`, `properties?` (names; all when omitted) | `{device_id, state, properties: {name: {value, unit?} \| {error}}}` |
| `execute_command` | `device_id`, `command`, `params?`, `dry_run?`, `wait_s?` | a job snapshot; with `dry_run`: `{valid, dry_run, device_id, command, params, risk, needs_approval, reasons, simulated?}` |
| `run_protocol` | `name`, `steps` (1 to 500), `dry_run?`, `wait_s?` | a job snapshot with `steps`; with `dry_run`: the validated plan with `steps`, `max_risk`, `needs_approval`, `reasons?`, `min_duration_s`, `max_duration_s`, `timing_note?` |
| `get_job` | `job_id`, `wait_s?` (default 0) | a job snapshot |
| `cancel_job` | `job_id` | a job snapshot; for a job that had already finished, also `cancelled: false` and a `next` that says nothing was cancelled |
| `get_lab_status` | none | `{lab, emergency_stop, devices: {id: {state, busy_with?, error?, connection?}}, active_jobs, active_job_count, active_jobs_note?, pending_approvals, pending_approval_count, warnings?, persistent?, simulated?}` |
| `wait` | `seconds` (0 to 86400), `until?` (`{device_id, property, op, value, timeout_s?}`) | `{waited_s, condition_met?, value?, remaining_s?, next?}` |
| `stop_device` | `device_id`, `reason?` | `{device_id, outcome: stopped \| failed \| not_connected, cancelled_jobs, jobs_still_running?, warning?, problems?, message?, properties_after_stop?}` |
| `emergency_stop` | `reason?` | `{emergency_stop, devices: {id: {outcome, ...}}, cancelled_jobs, message \| warning, jobs_still_running?, problems?}` |

In the two stop results, `warning` names every device that did not confirm its safe state and
every cancelled job that had not ended when the result was written. `emergency_stop` says
`message` instead only when every device accepted the stop and every job ended; the message says
that parts that were moving may still be coming to rest and that the devices' properties are read
before anyone reaches in. When `stop_device`'s outcome is `stopped` (the device accepted the stop),
the tool adds a `message` that says the same for the one device and, when the device could be read
within a couple of seconds, `properties_after_stop`: its simple readings (numbers, flags, short
texts) taken right after the stop. A device's `outcome` may carry
`error` with what went wrong. `problems` lists audit records that could not be written and, for
`emergency_stop`, a latch that could not be saved to disk; the stop went ahead regardless.

In `get_lab_status`, `emergency_stop` is `{engaged, reason?, engaged_by?, engaged_at?,
engaged_at_utc?, engaged_s_ago?, warning?, engaged_before_start?, held_back?}`, `connection` appears
for a device that is not connected because the lab started with the emergency stop engaged - then
`emergency_stop` has `held_back: {device id: connect_effects or null}`, the devices the reset will
connect with what each driver declares connecting does (`Lab.held_back_effects`), and, until this
process carries out an emergency stop, `engaged_before_start: true` (no device was stopped by this
process) - and each pending approval carries
`created_at_utc`, `expires_at_utc` and `expires_in_s` next to its items and reasons (never its
digest, which is for the person who decides). `wait` with `until.timeout_s` waits at most that long
for the condition, however long `seconds` is.

Rules every tool keeps:

* **Waiting.** `wait_s` and the wait of `wait` are bounded by the toolset's `max_wait_s` (default
  50 s; `execute_command` and `run_protocol` wait 20 s by default). A job that is not finished when
  the wait ends is returned as it is, with a `next` text that says how to follow it. `wait` counts
  in lab time: in a simulated lab that runs faster than real time, one call covers more.
* **Size.** A call larger than 64 KiB of JSON or nested deeper than 32 levels is refused
  (`invalid_parameters`), as is text with an unpaired surrogate. Every string in a result is cut at
  2000 characters, with a note, and non-printable characters are replaced by spaces. A result or
  reading larger than 16000 characters is replaced by a preview and, where the lab has a state
  directory, the path of a file in `<state_dir>/results/` that holds all of it (the directory is
  created with mode 0700, the files with mode 0600).
* **The stops are taken as they come.** `stop_device` and `emergency_stop` skip the size and
  schema checks: `emergency_stop` uses what it can of its arguments, `stop_device` needs only a
  `device_id` that names a device. Neither needs approval, and neither is refused while a session is
  throttled.
* **Refusals are counted.** Once `max_refusals_per_minute` (default 60) requests of a session have
  been refused within a minute, its further requests - dry runs included - are refused up front
  (`rate_limited`, scope `refusals`) until the minute is over, except for the stops and for stop
  commands.
* **`next`.** Results may carry `next`: a sentence for the model on what to do now (follow a job,
  read the device before repeating a command that failed after it started).
* **Nothing approves, nothing resets.** No tool and no argument approves a request or resets the
  emergency stop.

The tool descriptions and the lab's instructions for the model are text in `labmux.tools`; MCP
clients receive them as tool descriptions and server instructions ([mcp.md](mcp.md)).

### Errors

An error is an object:

```json
{
  "code": "invalid_parameters",
  "message": "invalid parameters for shaker.start_shaking: speed_rpm = 5000 is above the maximum of 3000 rpm",
  "retryable": false,
  "hint": "Fix the listed parameters; the accepted schema is in details.schema.",
  "details": {"violations": [{"param": "speed_rpm", "rule": "maximum", "message": "speed_rpm = 5000 is above the maximum of 3000 rpm"}],
              "schema": {"additionalProperties": false, "required": ["speed_rpm"], "type": "object",
                         "properties": {"speed_rpm": {"description": "Shaking speed. [rpm]", "exclusiveMinimum": 0, "maximum": 3000,
                                                      "type": "number", "x-unit": "rpm", "minimum": 200}},
                         "x-partial": "only the parameters named in the violations; describe_device has them all"}}
}
```

(`execute_command` on the simulated heater-shaker.) `details.schema` holds the part of the
effective parameter schema that the violations are about - the parameters they name, for an
unknown parameter the one it was probably meant to be, and `required` - marked `x-partial` when it
leaves parameters out; it is the whole schema when a violation concerns no single parameter.
`hint` and `details` appear when there is something to say. A tool result with an error is
`{"error": {...}}` with the error flag set; a job that failed or was denied carries its error in
the snapshot. Codes are stable: new ones may be added, an existing one is never given another
meaning (`labmux.errors`).

| code | retryable | meaning |
|---|---|---|
| `unknown_device` | no | no device with that id |
| `unknown_command` | no | the device has no command of that name (or it is opt-in and not enabled) |
| `unknown_property` | no | the device has no property of that name |
| `unknown_job` | no | no job with that id (old finished jobs are evicted) |
| `not_supported` | no | the capability defines the operation, this device does not implement it |
| `invalid_parameters` | no | the parameters break the schema or a limit; `details.violations` lists every problem |
| `invalid_protocol` | no | one or more steps of a protocol are invalid; nothing ran; `details.steps` |
| `safety_violation` | no | a safety rule refused the request (deny list, a declined request in its cool-down, a rule that failed or changed the parameters) |
| `rate_limited` | yes | too many actions or read-only commands per minute (`details.counts: "readings"` for the latter), too many requests waiting for approval or too many unfinished jobs, or too many refusals (`details.scope`: `session`, `lab` or `refusals`) |
| `interlock` | no | an interlock or the driver's `precheck` refused, or could not be checked |
| `emergency_stop_active` | no | the lab is in emergency stop; only a person can reset it |
| `approval_denied` | no | a person said no |
| `approval_timeout` | no | nobody answered in time |
| `approval_unavailable` | no | approval is needed and no channel can ask anyone (or an approval would no longer be fresh) |
| `approval_already_decided` | no | an approval was answered a second time, differently; the first answer stands |
| `device_busy` | yes | the device is running another action or is being stopped |
| `not_cancellable` | no | the job is running a command that cannot be interrupted |
| `stopped` | no | a stop ended the command; its job is `cancelled` |
| `shutting_down` | no | the lab is closing |
| `device_not_connected` | yes; no while the emergency stop holds it back | the device is configured but not connected. A device that the lab did not connect because it started with the emergency stop engaged answers with `retryable: false` until an operator resets the stop, which connects it |
| `identity_mismatch` | no | the instrument that answered is not the one the configuration pins |
| `device_error` | no | the instrument reported a fault; `details.device_code` holds its own code |
| `driver_error` | no | the driver broke its contract, for example with a malformed result |
| `communication_error` | yes | the transport failed |
| `timeout` | yes | no answer, or no end, in time; for a command that acts the lab reports it not retryable, with `details.outcome: "unknown"` |
| `outcome_unknown` | no | the request was sent and whether it was carried out is unknown |
| `audit_unavailable` | no | the audit log could not be written, or the volume of the state directory has less free space than `min_free_state_mb` (`details: {free_bytes, floor_bytes}`), so nothing was done (stops still go ahead) |
| `configuration_error` | no | the configuration, a driver definition or a plugin is invalid |
| `error` | no | a refusal with no more specific code (an unknown tool name) |
| `internal_error` | no | an exception that is not a labmux error: a bug in a driver or in labmux |

The built-in agent (`labmux.agent`) adds outcomes for calls it did not pass to the lab:
`skipped` (an earlier call in the same reply failed or has not finished), `limit_reached` (a limit
of the turn), `interrupted` (a person interrupted the turn), `not_run` (the reply that asked for
the call was incomplete or damaged), `duplicate_call_id` and `internal_error`; and the exceptions
`agent_busy`, `backend_misuse` and `conversation_closed`. See [chat.md](chat.md).

## Protocols

`run_protocol` takes a `name` and a list of `steps`, each exactly one of:

```json
{"device_id": "shaker", "command": "start_shaking", "params": {"speed_rpm": 300}, "label": "mix"}
{"wait_s": 60}
{"wait_until": {"device_id": "shaker", "property": "temperature_c", "op": ">=", "value": 36.5, "timeout_s": 900, "poll_s": 1.0}}
{"read": {"device_id": "reader_1", "properties": ["temperature_c"]}}
```

* `device_id` may also be written `device`; the step records in the plan and in the job say
  `device_id`.
* `label` (at most 200 characters) is shown to the approver as the requester's words.
* `wait_s`: 0 to 86400. `wait_until.op`: `>`, `>=`, `<`, `<=`, `==`, `!=`; `timeout_s` above 0 to
  86400 (the protocol fails when it is reached); `poll_s` 0.05 to 3600, default 1. A condition
  whose value can never be compared with the property (by the property's schema type) is an
  invalid step.
* `read.properties`: all of the device's properties when omitted.
* At most 500 steps (`labmux.protocol.MAX_STEPS`).

Every step is validated before anything runs; an invalid protocol is refused whole
(`invalid_protocol`). The plan is approved once, as shown. Steps run strictly in order; execution
stops at the first step that fails, and completed steps are not undone. A protocol whose fixed
waits and condition time-outs add up to more than `max_protocol_duration_s` (86400 s) is refused,
and so is one in which a step that needs approval cannot start within `approval_valid_for_s`
(3600 s) of the approval because of the fixed waits before it; split it. When the protocol runs,
the time every earlier step took counts - commands, readings and conditions as measured, fixed
waits as planned - and a step that needs approval whose turn comes later than
`approval_valid_for_s` after the approval is refused then, which ends the protocol. A plan summary
whose approval depends on how long commands take says so in `timing_note`.

Repeats are checked for every step that acts (not read-only, not idempotent, not a stop command):

* When the plan is checked, a step identical (device, command, resolved parameters) to an action
  of the same session within `duplicate_window_s` needs a person's approval, also where standing
  approvals cover every step. The approval item gives the reason (`identical to job-..., which
  finished 12 s ago - running it again acts a second time`). When the step's turn comes, a repeat
  that is new by then refuses the step (`approval_unavailable`; the protocol ends `denied`).
* A step identical to an earlier step of the same plan is flagged the same way (`step 3 repeats step
  1 of this plan: it acts a second time`), unless fixed waits of at least `duplicate_window_s` are
  planned between the two. The durations of commands, conditions and readings are not known when
  the plan is checked and count as zero. One approval of the plan covers all its repeats. A
  standing approval bounds each step, never the sum of what a plan does.
* When a step's turn comes, a person's "no" to the same command on the same device for this
  session within `denial_cooldown_s` refuses it (`safety_violation`), also when the plan was
  approved before that "no".

The exemptions of the single-command checks apply unchanged (a simulated device with
`confirm_simulated: false`).

## Versioning

* **The descriptor format**, `SPEC_VERSION` in `labmux.model`, is `"1"`. It appears as `labmux` in
  every document and descriptor. It changes only for incompatible changes.
* **A capability's version**, `major.minor`: the minor for additions, the major for breaking
  changes. Adding a member, even an optional one, is a new minor version, because a driver
  implements members by method name and an existing driver may already have a method of that name.
* **The configuration format**: `labmux: 1` at the top of `lab.yaml`, an integer; a file with
  another number is refused, and so is a value that is not an integer (`"1"`, `true`, `1.0`).
* **The declarative driver format**: `labmux_driver: 1` ([declarative-drivers.md](declarative-drivers.md)).
* **Error codes** are added, never repurposed.
* **Reserved names.** Every public attribute of `Device` is a name no command or property may
  have. New public API on `Device` takes a name from capabilities and drivers, so it is added only
  in a new minor version of labmux and listed in [CHANGELOG.md](../CHANGELOG.md).

labmux is at version 0.1.0; until 1.0 a minor version may change interfaces. What counts as public
API is listed in the docstring of the package (`labmux/__init__.py`): the names in `__all__` of
`labmux.errors`, `.model`, `.capability`, `.device`, `.capabilities`, `.transports`, `.safety`,
`.registry`, `.lint`, `.testing`, `.lab`, `.tools`, `.config`, `.jobs`, `.context`, `.sim`,
`.declarative`, `.agent`, `.agent.testing` and `.mcp_server`, and the entry points
`labmux.chat.run_chat`, `labmux.web.create_app` and `labmux.web.run_console`. Anything with a
leading underscore is not public.

## Conformance

What a driver must do to conform: build a valid interface (every command valid as above, every
required member of each claimed capability implemented with a matching signature), follow the
naming and unit rules, keep to the execution rules above, and narrow the capability's ranges to
what its instrument can do. Much of it can be checked without the instrument.

**`labmux.testing.check_driver`** runs the conformance checks against the driver's simulation and
returns a report (`report.ok`, `report.summary()`). Without creating a device it checks that the
class builds an interface, has a name, a description and a `stop()`, follows the lint, and narrows
its setpoints. Against the simulation - the driver's protocol emulator where it has one, so that its
own parsing code runs - it checks that the device connects and identifies itself; that every
property reads with the declared type; that `stop()` works when idle, twice in a row, in two
overlapping calls and when it is itself cancelled, and so does every stop command; that every
read-only command without required parameters runs; that the commands given in `exercise` run and
return what they declare; that a long-running command can be cancelled and leaves the device
stoppable; that every command that acts, cut short a few milliseconds in, gives way and is followed
by a working `stop()`; that members added at run time follow the conventions; and that the device
reconnects after a disconnect. A `stop()` or a command that swallows its cancellation is an error,
reported within the check's time limit instead of hanging the check. The static checks include the
lint of every non-standard capability the driver implements, against the standard library.

**`labmux check`** runs these for a lab:

```bash
labmux check
```

```text
lab.yaml: valid. Lab "Demo bench" - SIMULATED - no real hardware - 11 device(s).

sim.liquid_handler (device liquid_handler): ok
sim.plate_reader (device plate_reader): ok
...
sim.incubator (device incubator): ok

All checks passed.
```

Without options it validates the configuration and reports every problem at once, builds the lab
(the policy review included: a safety entry that matches nothing is an error), and runs
`check_driver` once per driver and option set, the checks of declarative driver files, a check
that no member of a scaffolded driver still raises `NotImplementedError`, and a check of the `agent`
section (limits, backend, backend settings) that does not make the backend. `--driver NAME|FILE`
checks driver classes or files on their own, `--json` prints the report, and `--connect` also
connects the configured devices for real, identifies them and reads their properties once. No
command is sent, but connecting runs each driver's connect sequence (`on_connect`), which acts on
some instruments: the confirmation that real instruments need (`--yes`, or typed at the terminal)
lists what their drivers declare in `connect_effects` - for example, the NE-1000 driver writes the
syringe diameter and a program to the pump ([NE-1000](drivers/newera-ne1000.md#connect)), and the
PyLabRobot bridge initialises the robot, which moves it
([PyLabRobot](drivers/pylabrobot.md#connecting)). While the emergency stop is engaged, `--connect`
connects nothing and reports each device as `not connected: the emergency stop is engaged (reset
it to connect)`. The exit status is 0 when everything passed.

What conformance does not show is whether the real instrument does what the emulator does. Passing
makes a driver well-formed; only use at the bench with a person watching makes it `community` or
`verified` ([writing-drivers.md](writing-drivers.md#maturity)).
