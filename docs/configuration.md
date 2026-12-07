# The lab configuration: `lab.yaml`

One YAML file says what is on the bench, how each instrument is connected, and how careful the
lab is. This page describes every key. [concepts.md](concepts.md) explains the ideas behind them;
the safety reading of the policy is in [SAFETY.md](../SAFETY.md).

Every command that works on a lab looks for the file in this order: the `-c PATH` option, the environment variable
`LABMUX_CONFIG`, then `lab.yaml` in the current directory. `labmux init` writes a starting file
with a bench of simulated instruments. `labmux check` validates a file and reports every problem
at once:

```bash
labmux check -c lab.yaml
```

The JSON Schema of the file, for editors and other tools, is one of the documents that
`labmux spec --out DIR` writes (`DIR/config.schema.json`); from Python it is
`labmux.config.config_json_schema()`.

A lab configuration is trusted input: it names Python code to load (drivers, transports, rules,
plugin modules). Treat it like code, and keep it where no model and no program a model controls
can write.

## A first file

```yaml
# lab.yaml
labmux: 1
lab:
  name: Bench 3
  description: Shared sample-prep bench in room 2.14. Plates are 96-well unless a note says otherwise.

safety:
  confirm_at: moderate

devices:
  shaker:
    driver: sim.heater_shaker
    name: Heater-shaker, left
    notes: Holds one 96-well plate. Never above 70 degC with PCR plates.
    limits:
      set_temperature: {temperature_c: {max: 70}}

  balance:
    driver: mettler.sics_balance
    transport: {type: serial, port: /dev/ttyUSB0}
    identity: {serial: "B207696838"}
    simulate: true
```

Every YAML block on this page that starts with `# lab.yaml` is a complete file; the documentation
tests load and build each one in simulation.

## Top-level keys

| key | default | what it is |
|---|---|---|
| `labmux` | `1` | version of the file format, an integer. labmux 0.1 reads format 1 and refuses any other, and a value that is not an integer (`"1"`, `true`, `1.0`): "labmux: '1' is not the number of a configuration format", hint "Write 'labmux: 1' (a number, not text)." |
| `lab` | | `name` (default `lab`) and `description` (default empty): shown to operators and to the model |
| `devices` | none | the instruments, by id ([below](#devices)) |
| `transports` | none | connections that several devices share ([below](#shared-transports)) |
| `safety` | | the safety policy ([below](#the-safety-policy)) |
| `simulation` | | `time_scale` and `seed` for simulated devices ([below](#simulation)) |
| `state_dir` | `.labmux` next to the file | where the lab keeps what must survive a restart ([below](#the-state-directory)) |
| `audit` | | where and how the audit log is written ([below](#audit)) |
| `plugins` | none | Python modules to import before devices are built ([below](#plugins)) |
| `agent` | | the built-in chat agent ([below](#agent-and-server)) |
| `server` | | where `labmux serve` and the console listen ([below](#agent-and-server)) |

Unknown keys are errors, so that a misspelt key cannot be silently ignored. The file's own
sections are checked when it is loaded, all problems at once; a device's `options` and a transport
section are checked by the driver or transport that reads them; `agent.options` and `agent.limits`
when a chat starts ([below](#agent-and-server)):

```text
error: lab.yaml is not valid:
  safety.confirm_at: Value error, not a risk level: 'modrate'; use safe, low, moderate or high
  safety.allow.0: Value error, a standing approval must name its device and its command (device and command missing); write "*" if it is really meant for all of them
  devices.shaker.limit: unknown key (did you mean 'limits'?)
hint: docs/configuration.md describes every section; 'labmux spec' writes config.schema.json, a JSON Schema of the file that editors can check it against.
```

A key written twice in one mapping, at any level - a second `safety:`, a second `limits:` under
one device, a device id used twice - is refused with both line numbers, because YAML would keep
only the second and silently drop the first:

```text
error: lab.yaml: line 7: the key 'safety' appears twice at the top level (first on line 2); the second would silently replace the first
hint: Merge the two into one section. Settings written under the first would otherwise be lost (YAML keeps only the last of two equal keys).
```

A merge key (`<<:`) whose values are overridden on purpose is still accepted.

## Devices

`devices` maps a device id to its entry. The id is what people, scripts and models use: lower
case letters, digits and underscores, starting with a letter, at most 32 characters, with no two
underscores in a row and none at the end (`__` separates device and command in the names of the
per-device tools, `shaker_1__start_shaking`).

| key | default | what it is |
|---|---|---|
| `driver` | required | which driver runs the device (forms below) |
| `name` | the id | a name for people |
| `notes` | empty | what the model and the operators should know about this unit: where it is, what is loaded on it, house rules. Shown with the device |
| `transport` | none | how it is connected: an inline section or the name of a shared transport |
| `options` | none | the driver's own settings; see the driver's page under [drivers/](drivers/index.md) |
| `identity` | none | what the instrument must report about itself when it connects ([below](#identity-pinning)) |
| `limits` | none | narrower ranges for parameters: `{command: {parameter: {min, max, allowed}}}` |
| `risks` | none | higher risk for commands on this unit: `{command: high}` |
| `escalations` | none | thresholds that raise the risk of a request: `{command: [{param, above / below / equals, risk, reason}]}` |
| `enable` | none | opt-in commands to switch on for this unit: `[send_raw_command]` |
| `simulate` | `false` | replace this device by its simulation |
| `connect_timeout_s` | `safety.connect_timeout_s` | how long connecting this device may take, above 0 and at most 3600 s: for an instrument that initialises itself when connected |
| `enabled` | `true` | `false` keeps the entry in the file without loading it |

### `driver`

Four forms:

* a registered name: `sim.heater_shaker`, `mettler.sics_balance`. `labmux plugins --group drivers`
  lists the names this installation knows; [drivers/index.md](drivers/index.md) describes them;
* an import path: `mylab.drivers:ThermoBath`;
* a Python file next to the configuration and a class in it: `./drivers/bath.py:ThermoBath`;
* a declarative driver file: `./drivers/os20_stirrer.yaml` ([declarative-drivers.md](declarative-drivers.md)).

Relative paths, here and everywhere in the file, are relative to the directory of the
configuration file.

### `transport`

How the instrument is reached. Inline, with a `type` and the settings of that type:

```yaml
# lab.yaml
labmux: 1
devices:
  balance:
    driver: mettler.sics_balance
    transport: {type: serial, port: /dev/ttyUSB0}
    simulate: true
  robot_temp:
    driver: opentrons.temperature_module
    transport: {type: http, base_url: "http://192.168.50.10:31950"}
    simulate: true
```

A driver states the line settings its instrument's manual prescribes (its `transport_defaults`:
for the balance 9600 baud, 8N1, CR LF). They are merged under the device's own `transport:`
section; the section wins key by key. A driver default is passed only to a transport type that has
a setting of that name, also when the transport class takes `**kwargs`. When serial line settings
(`baudrate`, `bytesize`, `parity`, `stopbits`, `xonxoff`, `rtscts`, `dsrdtr`) are left out for a
real instrument - a `tcp` connection to a serial-to-Ethernet converter - the lab warns once per
device that they must be set on the converter; any other default the type has no setting for is
dropped silently:

```text
warning: device 'balance': transport: the driver prescribes the serial line settings baudrate=9600, bytesize=8, parity='N', stopbits=1, xonxoff=False, rtscts=False, which transport type 'tcp' has no setting for. If the instrument is reached through a serial-to-Ethernet converter or another adapter, set them there; otherwise it may not answer.
```

The site always chooses the `type`. A driver may restrict the types it works with (`transport_types`
in Python, `transport.types` in a YAML driver; the names of registered transport plugins count);
another type is refused with a message that lists the allowed ones. That holds for devices built in
Python as well.

The four built-in types and their settings:

| type | settings (default) | needs |
|---|---|---|
| `serial` | `port` (required: `/dev/ttyUSB0`, `/dev/serial/by-id/...`, `COM3`, or a pyserial URL such as `socket://host:port`), `baudrate` (9600), `bytesize` (8), `parity` (`N`), `stopbits` (1), `xonxoff`, `rtscts`, `dsrdtr` (false), `dtr`, `rts` (unset), `exclusive` (true), `settle_s` (0), `timeout_s` (2), `write_termination`, `read_termination` (`"\n"`), `encoding` (`ascii`), `resync_settle_s` (0.2), `resync_timeout_s` (2) | `pip install 'labmux[serial]'` |
| `tcp` | `host`, `port` (required), `connect_timeout_s` (5), `nodelay`, `keepalive` (true), `timeout_s` (2), `write_termination`, `read_termination` (`"\n"`), `encoding` (`ascii`), `resync_settle_s` (0.2), `resync_timeout_s` (2) | nothing |
| `visa` | `resource` (required, a VISA resource string), `backend` (the system VISA library; `"@py"` for pyvisa-py), `open_timeout_s` (5), `timeout_s` (2), `write_termination`, `read_termination` (`"\n"`), `encoding` (`ascii`), `resync_settle_s` (0.2), `resync_timeout_s` (2) | `pip install 'labmux[visa]'` |
| `http` | `base_url` (required), `timeout_s` (10), `connect_timeout_s` (5), `headers`, `token`, `token_header` (`Authorization`), `token_prefix` (`Bearer`), `verify_tls` (true, or a CA file), `follow_redirects` (false), `keep_alive` (true), `max_response_bytes` (32 MiB) | `pip install 'labmux[http]'` |

A serial device without pyserial is refused when the lab is built, not when it connects: `labmux
check` fails with "device 'balance_1': transport: serial transport: pyserial is not installed
(Install it with: pip install 'labmux[serial]')", and `labmux devices` and `labmux describe` show
the device as `CANNOT BE BUILT`.

The docstrings of `labmux.transports.serial`, `.tcp`, `.visa` and `.http` say what each setting
does. `resync_settle_s` is how long the line must be silent after an exchange that was cut short
before the next command is written, so that a late reply is not taken for the next answer. A
transport plugin adds a type of its own ([extending.md](extending.md#transports)); `type` also
accepts `package.module:Class` and `./file.py:Class`.

### Shared transports

Instruments on one line - pumps daisy-chained on RS-485, channels of one controller - share one
transport, defined once under `transports:` and named by each device:

```yaml
# lab.yaml
labmux: 1
transports:
  pump_line:
    type: serial
    port: /dev/ttyUSB1
    baudrate: 19200
    write_termination: "\r"
    read_termination: "\x03"
    timeout_s: 1.0
devices:
  pump_a:
    driver: newera.ne1000
    transport: pump_line
    options: {address: 0, syringe_diameter_mm: 26.59, syringe_volume_ml: 60}
  pump_b:
    driver: newera.ne1000
    transport: pump_line
    options: {address: 1, syringe_diameter_mm: 26.59, syringe_volume_ml: 60}
```

A shared transport takes no driver defaults (two drivers could disagree), so its section gives
every setting the instruments need; here the NE-1000's, from
[drivers/newera-ne1000.md](drivers/newera-ne1000.md). It is opened once for all its devices. It is
built only if a device that uses it is not simulated. In simulation every device gets its own
emulator, also when the real devices share a transport: the two pumps above do not see each
other's traffic in a dry run.

### `options`

Passed to the driver and validated by it; an unknown or missing option is an error that names it.
An option the driver declares as a path is taken relative to the configuration file. Each driver's
page lists its options.

### Identity pinning

`identity` names what the instrument must report about itself when it connects. If another
instrument answers - a USB adapter that came back under another port name, two identical balances
swapped on the bench - the device stays out of service with `identity_mismatch`, and nothing is
sent to it:

```yaml
# lab.yaml
labmux: 1
devices:
  balance:
    driver: mettler.sics_balance
    transport: {type: serial, port: /dev/ttyUSB0}
    identity:
      serial: "B207696838"
    simulate: true
```

Each value is compared as text and may contain `*` and `?` wildcards; a key the instrument does not
report counts as a mismatch. The keys depend on the driver (the Mettler-Toledo driver reports
`serial`, `model` and `firmware`); `labmux check --connect` shows what an instrument reports.
Simulated devices are not checked. Pinning is strongly recommended for USB and serial instruments,
whose port names can change between boots; a `/dev/serial/by-id/...` path helps as well.

### Limits, risks and escalations

These make one unit stricter than its driver. They can only narrow ranges and raise risk; anything
else is an error.

```yaml
# lab.yaml
labmux: 1
devices:
  shaker:
    driver: sim.heater_shaker
    notes: Adapter for PCR plates, which warp above 70 degC.
    limits:
      set_temperature: {temperature_c: {max: 70}}
      start_shaking: {speed_rpm: {min: 300, max: 1500}}
    risks:
      unlock_plate: moderate
    escalations:
      set_temperature:
        - {param: temperature_c, above: 45, risk: moderate, reason: cultures on this bench die above 45 degC}
```

* `limits`: `min` and `max` for numbers, `allowed` for a list of permitted values (for a list
  parameter: the values its elements may take). Only top-level parameters can be narrowed; the
  fields inside a structured parameter (the stages of a thermal profile) cannot. An optional
  parameter stays optional. A limit that excludes a parameter's default removes the default: the
  parameter must then be given, and the device's notes say so.
* `risks`: a higher base risk for a command on this unit. Lowering is refused:

  ```text
  error: the lab configuration has problems:
    lab configuration: cannot lower the risk of shaker.lock_plate from low to safe (Risk describes the hazard and can only be raised. To skip the confirmation prompt for a command, add a standing approval under 'safety.allow'.)
  ```

* `escalations`: exactly one of `above`, `below` or `equals`; the threshold must lie inside the
  parameter's range, or the escalation could never fire and is refused. A device's description
  (`labmux describe`, `describe_device`) leaves out an escalation of the capability or driver that
  the unit's limits put out of reach.

Some commands take one of several alternative parameters: a spin is given as `speed_rpm` or as
`rcf_xg` (`exactly_one_of`), a pumping run as `volume_ml`, as `duration_s` or as neither, in which
case it runs until it is stopped (`at_most_one_of`). A limit on one alternative would not bound a
request given as another, so it is refused unless every other alternative the device offers is
limited too; for an `at_most_one_of` group it is refused altogether, because a request may give
none of them:

```text
error: the lab configuration has problems:
  device 'spinner': lab configuration: spinner.spin: a limit on speed_rpm does not bound a request given as rcf_xg: rcf_xg, speed_rpm are alternatives (exactly_one_of) (Add a limit on rcf_xg as well, one that means the same for this unit.)
  device 'pump': lab configuration: pump.start_pumping: a limit on volume_ml does not bound a request given as duration_s or given as none of them (it then runs until stopped): volume_ml, duration_s are alternatives (at_most_one_of) (Remove the limit. To keep such runs in check, limit the other parameters of the command (the rate), and raise its risk (risks: {start_pumping: high}) so that a person approves each run.)
```

Escalations on alternatives follow the same rule: an escalation on one alternative must have one on
every other alternative, to at least the same risk, in the same `escalations:` block, and for an
`at_most_one_of` group the command's risk is raised as a whole with `risks:` instead:

```text
error: the lab configuration has problems:
  device 'spinner': lab configuration: spinner.spin: an escalation on speed_rpm (to high) does not cover a request given as rcf_xg: rcf_xg, speed_rpm are alternatives (exactly_one_of) (Add one for rcf_xg as well, with risk high or above, at a threshold that means the same for this unit: labmux does not convert between alternatives.)
```

Thresholds on alternatives are independent bounds: labmux does not convert between them - a speed
and a relative centrifugal force are related through the rotor radius, which only the driver knows
- so write each one for what it means on this unit:

```yaml
# lab.yaml
labmux: 1
devices:
  spinner:
    driver: sim.centrifuge
    limits:
      spin: {speed_rpm: {max: 3000}, rcf_xg: {max: 1500}}
    escalations:
      spin:
        - {param: speed_rpm, above: 2500, risk: high, reason: glass tubes in this rotor}
        - {param: rcf_xg, above: 1000, risk: high, reason: glass tubes in this rotor}
```

A limit wider than what the driver allows is refused with both bounds:

```text
error: the lab configuration has problems:
  lab configuration: shaker.set_temperature.temperature_c: max 120 is wider than the device allows (max 95); a limit can only narrow a range: narrow it or delete it (Limits make an instrument stricter than its capability, never more permissive.)
```

The risk of a stop command cannot be changed, and it cannot get escalations.

### Opt-in commands

Some commands are switched off until the configuration switches them on for one device: in the
standard library the raw passthrough `send_raw_command` (risk `high`, asked every time). Enabling
one is recorded in the audit log when the lab starts.

```yaml
# lab.yaml
labmux: 1
devices:
  gadget:
    driver: sim.serial_gadget
    notes: Answers MEAS?, UNIT?, STATUS?, LED ON and LED OFF.
    enable: [send_raw_command]
```

Naming a command that is not opt-in, or that the device does not have, is an error.

## The safety policy

The `safety:` section. Every key is optional; the defaults are deliberately conservative.

| key | default | what it does |
|---|---|---|
| `confirm_at` | `moderate` | requests at this risk and above wait for a person. `never` switches approvals off (only for a fully simulated lab; a lab with real devices is warned). An empty value is an error, so that a value commented out does not read as "never" |
| `confirm_simulated` | `true` | apply the approval rules to simulated devices too, so that a rehearsal behaves like the real run |
| `supervise_experimental` | `true` | ask a person before every action through an `experimental` driver on a real instrument, whatever its risk |
| `client_approval_max_risk` | `moderate` | the highest risk an MCP client's dialog may approve; riskier requests wait for labmux's own console. `never`: no client dialog approves anything |
| `allow` | none | standing approvals ([below](#standing-approvals)) |
| `deny` | none | commands that are refused outright ([below](#deny-rules)) |
| `interlocks` | none | conditions on another device's state ([below](#interlocks)) |
| `rules` | none | safety rules from plugins ([below](#rules-from-plugins)) |
| `approval_timeout_s` | 300 | how long a request waits for an answer; silence is a no |
| `approval_valid_for_s` | 3600 | how long an approval stays good. A protocol whose fixed waits put a step that needs approval beyond this time after the plan's approval is refused when it is checked. When it runs, the time of every step before the approved one counts - fixed waits, commands, conditions, readings - and a step whose turn comes later is refused then, which ends the protocol |
| `duplicate_window_s` | 60 | an identical, non-idempotent action from the same session while the first runs or within this time of its end is put to a person, even where a standing approval covers it. The same holds for a protocol step, and for a step that repeats an earlier step of the same plan without fixed waits of this length between them ([specification.md](specification.md#protocols)). 0 switches it off |
| `denial_cooldown_s` | 60 | after a person declines, the same session's requests for that command on that device are refused without asking for this long, protocol steps included when their turn comes. 0 switches it off |
| `max_actions_per_minute` | 120 | actions across the lab per minute; `null` switches it off |
| `max_actions_per_minute_per_session` | half of the above | actions per session per minute, counted first |
| `max_readings_per_minute` | 1200 | read-only commands (`read_weight`, `read_ph`) across the lab per minute. They need no approval and do not count as actions, but each is written to the audit log, so a loop of them could fill the disk. Stop commands and dry runs are not counted, and neither is `read_properties`, which writes no record. A refusal is `rate_limited` (`details.counts: readings`); `null` switches it off |
| `max_readings_per_minute_per_session` | half of the above | the same per session, counted first |
| `min_free_state_mb` | 32 | free space, in MB, kept on the volume of the state directory for stops. While less is free, every request that is not a stop is refused (`audit_unavailable`), so that an emergency stop can still be saved and recorded; stop commands, `stop_device`, the emergency stop, `cancel_job`, answers to approvals and the reset of the emergency stop go ahead. The lab warns when it starts with less than four times this free. `0` switches the check off; a lab without a state directory has none |
| `max_pending_approvals_per_session` | 3 | requests of one session that may wait for a person at once |
| `max_pending_approvals` | 20 | requests of all sessions together that may wait for a person at once; beyond it a request that needs approval is refused (`rate_limited`, scope `lab`); stop commands are never held back |
| `max_active_jobs_per_session` | 10 | unfinished jobs per session (stop commands not counted) |
| `max_refusals_per_minute` | 60 | refusals per session per minute before its requests (dry runs included) are refused up front and no longer recorded one by one; `null` switches it off |
| `max_protocol_duration_s` | 86400 | longest total of a protocol's waits |
| `request_id_ttl_s` | 3600 | how long a request id is remembered, so that a repeat returns the first job |
| `busy_wait_s` | 5 | how long a request waits for a busy device before giving up |
| `stop_timeout_s` | 10 | time each device gets to confirm its safe state on a stop |
| `connect_timeout_s` | 20 | time each device gets to connect when the lab starts |

Stop commands, `stop_device` and the emergency stop are never held back by anything in this
section.

### Standing approvals

A standing approval is a person's yes, given in advance and in writing, for requests that would
otherwise wait for one. Unlike `confirm_at`, `supervise_experimental` and `confirm_simulated`,
which change the questions asked about every request, it lets particular requests through, so
it is scoped:

```yaml
# lab.yaml
labmux: 1
lab:
  name: Plate bench
safety:
  allow:
    - device: shaker
      command: start_shaking
      max_risk: moderate
      params: {speed_rpm: {max: 2500}}
      reason: Mixing sealed plates up to 2500 rpm, SOP-12.
      expires: 2027-06-30
devices:
  shaker:
    driver: sim.heater_shaker
```

```bash
labmux call shaker start_shaking speed_rpm=2400 --dry-run
```

```text
valid: shaker.start_shaking, risk moderate; it would run without asking. Nothing was sent.
```

```bash
labmux call shaker start_shaking speed_rpm=2800 --dry-run
```

```text
valid: shaker.start_shaking, risk moderate; a person would be asked to approve it. Nothing was sent.
  moderate risk
  spill and labware-ejection hazard (above 2000 rpm)
```

The rules:

* `device` and `command` must both be written; `*` and `?` are wildcards. An entry that writes
  `"*"` for both is accepted with a warning that says what it covers.
* `max_risk` (default `moderate`): requests whose effective risk is above it are not covered, so an
  approval for "set the temperature" never covers a request that its parameters escalate to `high`.
  A standing approval with `max_risk: high` must have an `expires` date.
* `params`: `{parameter: {min, max, allowed}}`; the approval applies only while every listed
  parameter is given and within its bound. A parameter that none of the commands it selects has
  is an error (`its params name 'speed', which no command it selects has; did you mean
  'speed_rpm'?`).
* `expires`: an ISO 8601 date or time; afterwards the entry covers nothing. Without a time zone it
  is read as UTC.
* `reason` is written to the audit log next to every use.
* Commands marked always-confirm are never covered; neither is a request that repeats an identical
  action within `duplicate_window_s`, nor a protocol that repeats an acting step: a standing
  approval bounds each step, never the sum of what a plan does.
* A standing approval also covers the supervision of an experimental driver, once the lab trusts
  the driver for that command.

### Deny rules

A deny rule refuses matching commands whatever their risk and whoever asks:

```yaml
# lab.yaml
labmux: 1
safety:
  deny:
    - device: shaker
      command: set_temperature
      reason: The heating element is faulty; service is booked.
devices:
  shaker:
    driver: sim.heater_shaker
```

```bash
labmux call shaker set_temperature temperature_c=37 --dry-run
```

```text
error: shaker.set_temperature is forbidden by this lab's safety policy: The heating element is faulty; service is booked.
hint: This is a standing decision of the lab; do not look for a way around it.
```

`device` and `command` default to `*`. A deny rule never holds back a stop command; a rule written
for every command of a device says so when the lab is built.

### Interlocks

An interlock refuses matching commands unless a property of a device has the required value:

```yaml
# lab.yaml
labmux: 1
safety:
  interlocks:
    - when: {device: arm, command: "*_labware"}
      require: {device: centrifuge, property: rotor_at_rest, equals: true}
      message: The arm may only reach next to the centrifuge while its rotor is at rest.
devices:
  arm:
    driver: sim.robot_arm
  centrifuge:
    driver: sim.centrifuge
```

While the centrifuge spins, a request to move a plate is refused:

```text
interlock for arm.move_labware: The arm may only reach next to the centrifuge while its rotor is at rest. (currently centrifuge.rotor_at_rest = False)
```

* `require` takes exactly one of `equals`, `above` or `below`.
* The condition is checked when the request is made and again when the command starts. If the
  property cannot be read, the command is refused.
* The device the condition is read from is not held: its state can change while the command runs.
  This is a software interlock that catches mistakes early; it does not replace the interlocks of
  the instruments themselves.
* An interlock that names an unknown device or property is an error when the lab is built.

### Rules from plugins

A safety rule written in Python (a `SafetyRule` subclass) is added with `use` and its `options`:

```yaml
safety:
  rules:
    - use: quiet_hours                  # a registered name
      options: {start: "20:00", end: "07:00"}
    - use: ./rules.py:NoHeatingOvernight  # a class in a file next to lab.yaml
```

`use` takes a name registered in the `labmux.safety_rules` group, `package.module:Class` or
`./file.py:Class`. Rules from plugins run after the built-in ones and before the rule that decides
about approval; a rule can refuse or ask for approval, never approve. A rule that fails refuses
the request. labmux 0.1 registers no rules of its own; [extending.md](extending.md#safety-rules)
shows how to write one.

### How the policy is reviewed

When a lab is built from a file, the policy is checked against the devices it is meant for. What
can only be a mistake refuses the file; what may be meant is a warning shown by `labmux check`, the
console and `get_lab_status`.

Errors - entries that as written protect nothing:

```text
error: the safety policy has entries that match nothing in this lab:
  safety.deny[0] (shaker1.*): no device matches 'shaker1'; did you mean 'shaker'? As written it forbids nothing.
hint: Correct the device ids and command names (list_devices and describe_device show them), or remove the entries.
```

Warnings - entries that do less, or more, than they read as doing:

```text
warning: safety.allow[0] (*.*) is a catch-all: it approves in advance 8 command(s) on 2 device(s), up to moderate risk. Name the devices and commands it is meant for.
warning: safety.deny[0] (shaker.*) does not hold back stop commands: shaker.stop_shaking, shaker.stop_temperature_control. Nothing does - a stop command always runs.
```

## Simulation

```yaml
# lab.yaml
labmux: 1
simulation:
  time_scale: 100
  seed: 1
devices:
  incubator:
    driver: sim.incubator
  balance:
    driver: mettler.sics_balance
    transport: {type: serial, port: /dev/ttyUSB0}
    simulate: true
```

* `simulation.time_scale` (default 1, at most 100000): simulated processes run this many times
  faster than real time. It applies only when every device is simulated; in a lab with a real
  device it is ignored, with a warning.
* `simulation.seed`: fixes the simulated measurement noise, so the same steps give the same
  readings.
* `simulate: true` on a device replaces it by its simulation: the driver's protocol emulator where
  it has one (the driver's own code runs against it), otherwise a generic simulation built from the
  driver's capabilities. A generic one knows only what the driver's class publishes, and device
  commands the driver adds at run time are missing; settings for those are skipped with a warning.
* `--simulate` on the command line does the same for every device and keeps the lab's state apart,
  in `<state_dir>/simulated`, so that a rehearsal never mixes with the real lab's records.

Simulated instruments do not share samples: what a simulated liquid handler pipettes is not what a
simulated plate reader reads.

## The state directory

`state_dir` (default: `.labmux` next to the configuration file; relative paths are relative to
that file) holds what must survive a restart:

* `estop.json`: the emergency-stop latch. A file that cannot be read means "engaged";
* `audit.jsonl` and `audit.anchors.jsonl`: the audit log and its anchors;
* `lab.lock`: held by the process that operates the lab;
* `console.json`: how `labmux console` and `labmux estop` reach the running console;
* `mcp-client-token`: the MCP client token, once `labmux serve --mcp` has run;
* `results/`: command results too large to hand to a model whole;
* `simulated/`: the same for runs with `--simulate`.

labmux creates the state directory, and any missing parent, with mode 0700 and the files in it
with mode 0600, whatever the umask. A directory that already exists is left as it is; if others can
write to it, the lab says so in a warning when it starts. A lab without a state directory (one
built from a mapping in Python) keeps the latch and the audit log in memory and says so in its
warnings.

## Audit

```yaml
# lab.yaml
labmux: 1
audit:
  path: /var/lib/labmux/bench3/audit.jsonl
  anchor_path: /mnt/audit-anchors/bench3.anchors.jsonl
  anchor_every: 50
  fsync: true
devices:
  shaker:
    driver: sim.heater_shaker
```

| key | default | what it does |
|---|---|---|
| `path` | `<state_dir>/audit.jsonl` | where the log is written. With `--simulate` an explicit path gets `.simulated` before its suffix |
| `anchor_path` | next to the log, `<name>.anchors.jsonl` | where anchors (sequence number and hash of the newest record) are written, so that a shortened or replaced log can be detected. It protects best on storage the account running labmux cannot rewrite |
| `anchor_every` | 100 | write an anchor after this many records, counted from the last anchor, and when the lab closes. The first record of a new log is anchored at once, so a log with records always has an anchor |
| `fsync` | `true` | force each record to disk before going on |

`labmux audit verify` checks the chain and the anchors. A log in the state directory that has
records but no anchor file is reported `NOT VERIFIED` (exit status 1): records cut from its end
would not be noticed. [deployment.md](deployment.md) covers where to keep the anchors.

## Plugins

```yaml
plugins:
  - mylab.capabilities          # a module that can be imported
  - ./local_rules.py            # a file next to lab.yaml
```

Each module is imported before the devices are built: the place for capabilities, transports and
rules that register themselves without being an installed package. An installed package registers
through entry points and needs no entry here ([extending.md](extending.md#how-labmux-finds-plugins)).

## `agent` and `server`

Two sections configure front ends rather than the lab. Nothing in them changes what the lab
allows.

```yaml
# lab.yaml
labmux: 1
devices:
  shaker:
    driver: sim.heater_shaker
agent:
  backend: anthropic
  model: claude-opus-5-5
  instructions: Report temperatures in degC with one decimal.
  limits: {max_actions_per_turn: 10}
server:
  host: 127.0.0.1
  port: 8765
```

* `agent.backend` (default `anthropic`): a name from the `backends` plugin group (`labmux plugins
  --group backends`). `agent.model`: the model to ask for; the backend's default when left out.
  `agent.instructions` (at most 8000 characters) are added to the lab's instructions for the model.
  `agent.options` go to the backend unchanged and must be JSON values; never put a key or token
  here - backends take credentials from the environment. `agent.limits` bound one turn of the
  agent: `max_tool_calls_per_turn`, `max_actions_per_turn`, `max_repeated_failures`.
  [chat.md](chat.md#choosing-the-model) describes the options and
  [chat.md](chat.md#limits-per-turn) the limits. `labmux check` checks the section without making
  the backend (so it needs no credentials): an unknown limit, an unknown backend and settings the
  backend does not take are reported, and the check fails (`--json`: `agent_problems`):

  ```text
  lab.yaml: PROBLEMS in the agent section. Lab "lab" - SIMULATED - no real hardware - 1 device(s).
  error: agent.limits: there is no limit 'max_turns' (The limits are: max_actions_per_turn, max_repeated_failures, max_tool_calls_per_turn.)
  error: the model backend 'anthropic' does not accept these settings: got an unexpected keyword argument 'efort' (check agent.options and agent.model)
  ```

* `server.host` (default `127.0.0.1`) and `server.port` (default 8765): where `labmux serve` and
  the console listen; the command line's `--host` and `--port` win. Any host other than this
  computer makes the console reachable from the network: the lab warns about it, and `labmux serve`
  refuses to start without `--allow-remote` ([deployment.md](deployment.md)).

## Environment variables

`${NAME}` anywhere in a string value is replaced by the environment variable `NAME`;
`${NAME:-default}` uses `default` when it is not set. An unset variable without a default is an
error that names it.

```yaml
# lab.yaml
labmux: 1
devices:
  balance:
    driver: mettler.sics_balance
    transport:
      type: serial
      port: ${BALANCE_PORT:-/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K2XYZ-if00-port0}
    simulate: true
  robot:
    driver: opentrons.robot
    transport:
      type: http
      base_url: ${OT_ROBOT_URL:-http://192.168.50.10:31950}
    simulate: true
```

This is also the way to keep a secret such as an HTTP `token` out of the file. The substitution
happens before the file is validated, and only in values, not in keys.

## Checking a configuration

```bash
labmux check
```

```text
lab.yaml: valid. Lab "Bench 3" - SIMULATED - no real hardware - 2 device(s).

sim.heater_shaker (device shaker): ok
mettler.sics_balance (device balance): ok

All checks passed.
```

This is the output for [the first file](#a-first-file). `labmux check` validates the file, builds
the lab without connecting anything (the policy review included, and the lint of every capability
a plugin brings), and runs each driver's conformance checks against its simulation. `labmux check
--connect` also connects the devices, identifies them and reads their properties once. No command
is sent, but connecting runs each driver's connect sequence, which acts on some instruments (the
NE-1000 driver writes the syringe diameter and a program to the pump, the PyLabRobot bridge
initialises the robot); before it asks for the confirmation that real instruments need (`--yes`,
or typed at the terminal), it lists what their drivers declare about it (`connect_effects`):

```text
error: --connect would connect to 2 real instrument(s) (pump, balance): their ports are opened, each is asked to identify itself, and its properties are read once. Connecting also acts on some of them: pump - acknowledges the pump's power-up alarm, cancels a paused program (STP), writes the syringe diameter if it differs (which clears the volume counters) and a two-phase program (rate, then stop), and may clear the volume counters to set the volume unit; the pump stores these settings; balance - sends SI first, which ends a weight stream (SIR) that other software may have left running; otherwise it only reads the balance's identity, capacity and command list.
hint: Pass --yes to confirm that this is what you want.
```

(That is the refusal printed when no terminal can answer; at a terminal the same text is a
question.) [specification.md](specification.md#conformance) lists what the checks cover.

A device whose driver, simulator or transport plugin cannot be loaded, or whose settings are
wrong, stops every command that starts the lab (`check`, `call`, `read`, `chat`, `serve`, `mcp`):
a lab does not start without a device it was told to have. `labmux devices` and `labmux describe`
only look, so they list such a device as out of service and show the others:

```text
warning: device 'bath' could not be built and is out of service: device 'bath': cannot import 'acme_baths': No module named 'acme_baths' (To load a file that sits next to the lab configuration, name it as a path: './acme_baths.py' (with ':ClassName' where a class is meant).)
Lab "lab" - REAL HARDWARE - 2 device(s)

shaker  shaker  [simulated]
  driver: sim.heater_shaker (labmux Simulated microplate heater-shaker)
  capabilities: shaking, temperature_control, temperature_sensing

bath  bath  [CANNOT BE BUILT, out of service]
  driver: acme_baths:ThermoBath
  problem: device 'bath': cannot import 'acme_baths': No module named 'acme_baths' (To load a file that sits next to the lab configuration, name it as a path: './acme_baths.py' (with ':ClassName' where a class is meant).)
```

From Python the same choice is `labmux.config.build_lab(config, strict=False)`: each device that
cannot be built becomes a `labmux.config.UnbuiltDevice` - in the `error` state, with no commands or
properties, refusing to connect - its reason is a lab warning, and safety entries about only such
devices become warnings. The default, `strict=True`, refuses the lab and names every device that
could not be built and why.
