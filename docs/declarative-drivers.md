# Declarative drivers: your instrument in a YAML file

Most bench instruments - balances, stirrers, hotplates, pumps, baths, power
supplies, valves - are controlled by sending short lines of text over a serial
cable or a network socket, and their manual lists those lines in a few pages.
A *driver file* tells labmux how its standard commands ("set the temperature",
"start stirring") translate into those lines. You do not need to know Python,
and there is nothing to install: labmux reads the file as data.

This page has two parts: a **tutorial** that takes you from the manual to a
working driver, and a **reference** of everything a file can contain.

When is a driver file the wrong tool? When the protocol needs loops,
checksums (CRC), binary frames, or a state machine that remembers more than a
few yes/no facts. Then write a Python driver (see `docs/drivers/`); the
capabilities and the safety rules are the same.

> **Honesty first.** A driver that has not been run on the instrument is
> `maturity: experimental`, and labs supervise experimental drivers closely.
> Only write `maturity: community` or `verified` once a person has run the
> file on the real instrument. A file cannot promote itself: whatever it
> writes, labmux treats the driver as `experimental` until whoever loads it
> accepts the claim (see [`maturity`](#maturity)).

## Tutorial: your instrument in 30 lines

We will write a driver for an imaginary overhead stirrer, the ACME OS-20. Its
manual says:

* RS-232, 9600 baud; every command and every reply ends with a carriage return.
* `VER?` answers `OS-20 V<firmware>`.
* `SPD <rpm>` sets the speed (0 stops) and answers `OK`, or `E<code>` on an error.
* `SPD?` answers the current speed, e.g. `398`.

### 1. Choose the capability

labmux describes what instruments do with *capabilities*: standard sets of
commands and properties that mean the same on every instrument. A stirrer
implements `stirring`, which has the commands `start_stirring(speed_rpm,
duration_s)` and `stop_stirring()` and the property `stirring_speed_rpm`.
Their parameters, units, allowed ranges and risk levels are already defined
by the capability - your file only says which lines to send.

To see what a capability asks of your file - every command with its
parameters, units, allowed ranges and choices, every property, and which of
them you must map - run

```bash
labmux spec stirring
```

The commonest capabilities are `temperature_control`, `stirring`, `shaking`,
`pumping`, `weighing` and `power_supply`; a mistyped name gets a suggestion.

### 2. Write the file

```yaml
# labmux-driver
labmux_driver: 1
driver: mylab.os20_stirrer
vendor: ACME
model: OS-20
description: >-
  ACME OS-20 overhead stirrer (RS-232). Written from the manual and not yet
  run against the instrument.
transport:
  types: [serial]
  defaults: {baudrate: 9600, write_termination: "\r", read_termination: "\r"}
identify:
  query: "VER?"
  parse: "OS-20 V{firmware}"
errors:
  replies:
    - match: "E{code:d}"
      message: "the stirrer reported error {code}"
      codes: {3: speed out of range, 7: motor blocked}
capabilities: [stirring]
commands:
  start_stirring:
    steps:
      - query: "SPD {speed_rpm:.0f}"
        expect: "OK"
      - wait_s: duration_s
        when: duration_s
      - query: "SPD 0"
        expect: "OK"
        when: duration_s
  stop_stirring:
    query: "SPD 0"
    expect: "OK"
properties:
  stirring_speed_rpm:
    query: "SPD?"
stop:
  - {query: "SPD 0", expect: "OK"}
limits:
  start_stirring: {speed_rpm: {min: 30, max: 2000}}
risks:
  start_stirring: moderate     # the shaft and the impeller are within reach
checks:
  - call: start_stirring
    params: {speed_rpm: 400}
    exchange: [["SPD 400", "OK"]]
  - call: start_stirring
    params: {speed_rpm: 400, duration_s: 60}
    exchange: [["SPD 400", "OK"], ["SPD 0", "OK"]]
  - call: stop_stirring
    exchange: [["SPD 0", "OK"]]
  - read: stirring_speed_rpm
    exchange: [["SPD?", "398"]]
    value: 398
  - stop: true
    exchange: [["SPD 0", "OK"]]
  - call: start_stirring    # refused: the call fails, and the stop steps are sent
    params: {speed_rpm: 400}
    exchange: [["SPD 400", "E7"], ["SPD 0", "OK"]]
    error: "motor blocked"
```

Line by line:

* `labmux_driver: 1` is the version of this file format. `driver:` is the
  name the lab configuration can use: lowercase, dot-separated, starting with
  a prefix you own.
* `description:` is what operators and the AI model read about the device.
  Say plainly whether it has been tried on the instrument.
* `transport.defaults` are the connection settings from the manual. labmux
  fills the site's `transport:` section with them, so a lab only has to say
  which port (the site's values win where both say something).
* `identify` is asked once when labmux connects. If the reply does not look
  like `OS-20 V...`, labmux refuses to drive the instrument: a different
  instrument on that port is how hardware gets damaged.
* `errors.replies` turns `E7` into an error that says "motor blocked".
* `commands` maps each command of the capability to lines. `{speed_rpm:.0f}`
  inserts the parameter with no decimals. `wait_s: duration_s` with
  `when: duration_s` implements the timed variant: wait, then stop.
* `properties` maps each value labmux can read. A number reply needs no
  `parse:`; the default reads one number.
* `stop` is what labmux sends on an emergency stop, when a job is
  cancelled, and when a command fails after it has already sent something
  (the last check shows this: `E7`, then `SPD 0`). A file whose commands act
  on the instrument must have one.
* `limits` narrows the capability's speed range (up to 10 000 rpm) to what
  the OS-20 can do; `risks` raises the risk of starting it, because an
  overhead stirrer is more dangerous than a magnetic one. A file can only
  narrow limits and raise risks, never the opposite.
* `checks` are the manual's examples, written down so that labmux can test
  your file without the instrument: each lists what labmux must send and what
  the instrument answers (`null` for no answer).

### 3. Test it without the instrument

```bash
labmux check --driver ./drivers/os20_stirrer.yaml
```

labmux reads the file, reports *every* problem at once with its place and
line (`commands.start_stirring.steps[1].when (line 31): unknown name
'duraton_s'; did you mean 'duration_s'?`), and replays your checks. A check
fails if labmux would send anything other than the listed lines, or leaves a
listed line unsent. The exit status is 0 only when the file loads and every
check passes, so the command can run in CI.

The same from Python (a notebook, a test):

```python
import asyncio
from labmux.declarative import load_driver_file, run_checks

cls = load_driver_file("drivers/os20_stirrer.yaml")  # raises ConfigurationError listing every problem
for result in asyncio.run(run_checks(cls)):
    print(result)  # "ok    checks[0]: call start_stirring"
```

Each result is a `labmux.declarative.CheckResult`: `index` (the position in `checks:`), `label`
(`checks[0]: call start_stirring`), `passed` (a bool), `problems` (what went wrong, in words;
empty when it passed), `sent` (every message the driver sent, in order) and `expected` (the
exchange the check lists, as `(sent, reply or None)` pairs). In a test:
`assert all(r.passed for r in results), [str(r) for r in results if not r.passed]`.

To try a whole workflow before the instrument is connected, drive the class
against a scripted instrument that answers from a table:

```python
import asyncio
from labmux.declarative import load_driver_file
from labmux.transports.emulated import EmulatedTransport, ScriptedEmulator


async def rehearse() -> None:
    cls = load_driver_file("drivers/os20_stirrer.yaml")
    instrument = ScriptedEmulator(
        {"VER?": "OS-20 V2.1", "SPD 400": "OK", "SPD 0": "OK", "SPD?": "398"},
        command_termination="\r",
        reply_termination="\r",
    )
    transport = EmulatedTransport(instrument, write_termination="\r", read_termination="\r")
    stirrer = cls("stirrer_1", transport=transport)
    await stirrer.connect()
    await stirrer.invoke("start_stirring", {"speed_rpm": 400})
    print(await stirrer.read("stirring_speed_rpm"))  # 398.0
    await stirrer.stop()
    print(instrument.received)  # every line the driver sent


asyncio.run(rehearse())
```

### 4. Use it

```yaml
# in lab.yaml:
devices:
  stirrer_1:
    driver: ./drivers/os20_stirrer.yaml
    transport: {type: serial, port: /dev/ttyUSB0}
    identity: {firmware: "2.*"}
```

The path is relative to the lab configuration file. `simulate: true` in the
lab configuration does **not** use your file: a driver file has no simulator
of its own, so labmux replaces the device with its generic simulation of the
capabilities. That rehearses a workflow (the agent, approvals, limits), not
your file; your file is rehearsed by its checks and by the scripted
instrument above. Then try the real instrument with water in the vessel and
a person watching.

The two shipped drivers are registered by name: `driver:
scpi.power_supply` and `driver: namur.hotplate_stirrer` work in a lab
configuration without a path.

## Reference

### The file at a glance

| key | required | what it is |
| --- | --- | --- |
| `labmux_driver` | yes | the format version: `1` |
| `driver` | yes | registry-style name, e.g. `acme.thermo_bath` |
| `vendor`, `model` | no | shown to operators |
| `description` | yes | first paragraph = the device's description |
| `maturity` | no | the file's claim: `experimental` (default), `community` or `verified` |
| `transport` | no | connection defaults and the rules for what may be sent |
| `options` | no | settings the lab configuration may give (`options:`) |
| `state` | no | facts labmux remembers since connecting |
| `identify` | no | what is asked on connect, and what must be answered |
| `errors` | no | how the instrument reports faults |
| `capabilities` | yes | the standard capabilities implemented (may be `[]`) |
| `commands` | | capability commands -> steps |
| `properties` | | capability properties -> a query |
| `stop` | if anything acts | the steps that bring the instrument to its safe state |
| `limits`, `risks`, `escalations` | no | make the interface stricter |
| `extensions` | no | device-specific commands and properties |
| `checks` | no (strongly recommended) | example exchanges, run by `labmux check --driver` |

Unknown keys are errors, with a suggestion when the key looks like a typo.

### `maturity`

How far the driver has been tried, with the meanings of `labmux.Maturity`:
`experimental` (written from the documentation and run against an emulator
only), `community` (reported working on real hardware by at least one lab),
`verified` (tested on real hardware by the driver's maintainers).
Labs supervise drivers by maturity, so the value matters, and a file is not
allowed to vouch for itself: `load_driver_file` keeps what the file says in
`claimed_maturity` and makes the driver `experimental` (with a warning in
`definition_warnings`) unless it is called with `accept_maturity=True` by
someone who has checked the claim. `maturity: simulated` is refused: a driver
file talks to hardware.

### `transport`

```yaml
# labmux-driver
labmux_driver: 1
driver: mylab.scpi_lamp
description: A lamp controller that speaks SCPI over TCP. Not yet run against the instrument.
transport:
  kind: stream
  types: [tcp, visa]
  defaults: {port: 5025, write_termination: "\n", read_termination: "\n", timeout_s: 2}
  forbidden_in_values: "\r\n;\""
  queries_end_with: "?"
  max_reply_chars: 256
errors:
  after_command:
    query: "SYST:ERR?"
    parse: '{code:d},"{text}"'
    empty_when: code == 0
    max_reads: 10
    message: "the controller reported error {code}: {text}"
capabilities: []
extensions:
  commands:
    set_lamp:
      description: Switch the lamp on or off.
      risk: low
      idempotent: true
      params:
        lamp_on: {type: boolean, description: Whether the lamp should be on.}
      send: "OUTP {lamp_on}"
      map: {lamp_on: {true: "ON", false: "OFF"}}
  properties:
    lamp_on:
      description: Whether the lamp is on.
      type: boolean
      query: "OUTP?"
      map: {"0": false, "1": true}
stop:
  - send: "OUTP OFF"
checks:
  - call: set_lamp
    params: {lamp_on: true}
    exchange: [["OUTP ON", null], ["SYST:ERR?", '0,"No error"']]
  - call: set_lamp
    params: {lamp_on: true}
    exchange:
      - ["OUTP ON", null]
      - ["SYST:ERR?", '-221,"Settings conflict"']
      - ["SYST:ERR?", '0,"No error"']
      - ["OUTP OFF", null]                  # the stop steps follow the failure
      - ["SYST:ERR?", '0,"No error"']
    error: "error -221: Settings conflict"
  - read: lamp_on
    exchange: [["OUTP?", "1"]]
    value: true
  - stop: true
    exchange: [["OUTP OFF", null], ["SYST:ERR?", '0,"No error"']]
```

* `kind` is `stream` (serial, TCP, VISA: a stream of text lines); it is the
  default and the only kind a driver file can use.
* `types` restricts the transport types the driver works with: a lab that
  chooses another type for the device is refused. Leave it out to allow
  every stream transport. Each entry is a registered type - `serial`, `tcp`,
  `visa`, or a plugin's type such as `acme.subpipe` once its package is
  installed (`labmux plugins` lists them); a misspelt one is a load error.
  An instrument on a serial line is often reached through a serial-to-TCP
  bridge, so list `tcp` too unless its protocol cannot work over one.
* `defaults` holds the manual's connection settings: `baudrate`, `bytesize`
  (e.g. `7`), `parity` (`N`, `E`, `O`), `stopbits`, `write_termination` (added
  to every message), `read_termination` (ends every reply), `timeout_s`,
  `port` for TCP, `encoding`, and `resync_settle_s` (default 0.2): how long
  the line must be quiet before labmux trusts it again, which is also how long
  it listens after a `send:` for a refusal (see
  [Replies and requests](#replies-and-requests)). Write line endings in double
  quotes: `"\r\n"`. The lab configuration's `transport:` section is merged
  over these, key by key, and always chooses the `type`.
* `forbidden_in_values` (default `"\r\n;"`) - characters that may never come
  from a parameter. Control characters (line breaks, NUL, ...) and non-ASCII
  characters are always refused. Put here whatever separates commands in your
  protocol (`;` in SCPI) or ends a quoted string (`"`).
* `queries_end_with` - for protocols where only queries are answered (SCPI:
  headers ending in `?`). labmux then refuses, at load time, a `query:` that
  the instrument will not answer (labmux would wait for nothing) and a
  `send:` whose answer would be left unread. It is also what lets labmux tell
  that a message only asks, which an extension needs to be `risk: safe` and
  which every extension *property* needs. Without it, labmux listens after
  each `send:` for a refusal (see [Replies and requests](#replies-and-requests)).
  Do not set it for an instrument that acknowledges its commands (`OK` after
  a set command): such an instrument answers more than queries.
* `max_reply_chars` (default 512) - longer replies are an error. A reply is
  untrusted input.

### `options`

Settings that differ between installations of the same instrument - a bus
address, which channel number is which sensor. The lab configuration sets
them under the device's `options:`; the file gives defaults.

```text
options:
  address: {type: integer, default: 1, minimum: 0, maximum: 99, description: RS-485 bus address.}
```

`type` is `integer`, `number`, `boolean` or `string`; `description` is
required. A `string` option needs an `enum` (list of allowed values) or a
`pattern`, because options can be sent. A `pattern` is a regular expression
the *whole* value must match (the rules of [patterns](#patterns-what-is-read)
apply, so it can never take long), and text is at most `max_length`
characters (default 256), checked before the pattern. `secret: true` marks a
text option that is a password or key: it is stored as a secret, and error
messages and logs show `***` instead of its value, also when it is part of a
message that failed. Options are names in templates: `"SS{address:02d}
{temperature_c:.1f}"`, and in `scale:`/`offset:`/`value:` of properties.

### `state`

A few facts labmux remembers, reset to the values given here every time it
connects. Steps change them with `set:`; templates, `when:`, `require:` and
`null_when:` read them. Use state for what the protocol cannot tell you, for
example whether labmux switched heating on (see
`src/labmux/drivers/definitions/namur_hotplate_stirrer.yaml`) or whether
setpoints were given since connecting (the power supply file). `null` is a
good starting value for "not known": `null_when: heating_on == false` is true
only for a heater labmux knows to be off.

State is changed only by commands that succeed: the `set:` steps of a command
take effect when the whole command (error queue included) went through. When
a command that acts fails after it has sent something, is cancelled, or a
stop is not confirmed, labmux no longer knows what the instrument did, so
*every* state value goes back to the value given here - the value it has
right after connecting - and not to what it was before the command. That
forgets more than the failed command changed, on purpose: after a failed
`enable_output` the power supply file's `setpoints_given` is false again, so
`set_output` must be called before the output can be switched on. Then the
stop steps run (their own `set:` steps count if they went through cleanly).
The error's details say so (`after_failure.state`), and a check can test it
with `state_after:`.

### `identify`

```text
identify:
  query: "*IDN?"
  parse: "{vendor},{model},{serial},{firmware}"
  expect: {model: "TB-1*"}
```

Asked once on connect. The fields of `parse` become the device's identity,
which the lab configuration can pin (`identity: {serial: "B123*"}`). `expect`
lists what any instrument for this file must report (`*` matches anything);
a different answer refuses the connection with an identity-mismatch error.

### `errors`

`replies:` - patterns checked against *every* reply before anything else
(before `expect`, `parse` and `verify`). A match fails the command with
`message` (placeholders are fields of the match); `codes:` translates a
`{code}` field into words, which are added to the message. Codes are compared
as written in the reply, with a leading `+` and leading zeros ignored, so
`{7: motor blocked}`, `{"7": ...}` and a reply `E07` all agree. A step or
property whose normal reply could look like an error (a reading that may be
`-86`) says `error_replies: false`, and the rules are not applied to its
replies.

`after_command:` - an error queue that is read after every command that acts
(and after `stop`), for protocols whose set commands never answer (SCPI).
labmux asks `query` until `empty_when` is true, at most `max_reads` times
(default 10). The first entry fails the command; the others are read so that
the next command starts clean. During `stop`, a failure is reported but every
stop step is still sent.

### `commands` and `properties`

Each key under `commands:` is a command of a listed capability; each key
under `properties:` a property. Every *required* member of each capability
must be mapped (the error lists what is missing); optional members you leave
out are simply absent. A name that no capability defines is an error that
points you to `extensions:`.

A command is a list of `steps:`. A command with one step can write that
step's keys directly (`query: "SO 0"` with `expect: "OK"`). Extra keys of a
command:

* `unsupported: [ramp_rate_c_min]` - optional capability parameters the
  instrument does not have. They disappear from what callers are offered.
* `require:` - preconditions checked before a human is asked to approve and
  again just before the command runs, e.g.
  `[{when: setpoints_given, message: "call set_output first"}]`.
* `result:` - for capability commands that return something:
  `{weight_g: value, is_stable: "flag == 'S'"}`, expressions over the fields
  read from replies, the parameters, options and state. `labmux spec
  CAPABILITY` lists the result fields a command must
  return.
* `on_failure:` - what is sent when the command fails after it has already
  sent something: `stop` (the default: the file's `stop:` steps), `nothing`
  (only for commands whose half-done effect is harmless; the error then says
  that nothing was sent), or a list of steps with the same rules as `stop:`.
  The error message names what was sent and whether it went through; if it
  did not, it asks for the instrument to be checked in person.

A property is one query:

| key | what it does |
| --- | --- |
| `query` | the message to send |
| `parse` | the reply's shape; must have a `{value}` field. Default: one number (`{value:f}`), one whole number, or the whole reply |
| `scale`, `offset` | `value * scale + offset`, to convert to the standard unit; numbers or expressions over options (`scale: "0.1 if tenths else 1"`) |
| `value` | an expression over the reply's fields, options and state that *is* the property, e.g. `"bit(status, 3) == 1"` or `"int(raw, 16) / 10"` |
| `map` | translate reply words: `{"0": false, "1": true}`. Required for true/false properties |
| `verify` | a condition the reply must meet, e.g. `channel == 2` |
| `null_when` | the property is null when this is true (only where the capability allows null) |
| `timeout_s` | wait this long for the reply instead of the transport's default |
| `error_replies` | `false`: `errors.replies` are not applied to this property's replies |

### Steps

| key | what the step does |
| --- | --- |
| `send: "<template>"` | sends one message the instrument does not answer; labmux listens briefly for a refusal (see [Replies and requests](#replies-and-requests)) |
| `query: "<template>"` | sends one message and reads one reply |
| `expect: "<pattern>"` | (query) the reply must have this shape, else the command fails and shows the reply |
| `parse: "<pattern>"` | (query) the reply's fields become names for `verify`, `result` and `until` |
| `verify: <condition>` | (query) checked after the reply, e.g. `abs(value - temperature_c) <= 0.1` |
| `map: {name: {value: word}}` | (send, query) words to send for a parameter: `{direction: {forward: INF, reverse: WDR}}` |
| `timeout_s: 10` | (send, query, until) a longer wait for slow replies |
| `error_replies: false` | (query, until) the reply is not checked against `errors.replies` |
| `read: true` | (query, until) this message only asks the instrument, so a property may send it too (see [`extensions`](#extensions)); not in `stop:` or `on_failure:` |
| `wait_s: <number or expression>` | waits; progress is reported for long waits |
| `until: {query, parse, done, poll_s, timeout_s}` | asks `query` every `poll_s` seconds until `done` is true; fails after `timeout_s` |
| `set: {name: <expression>}` | changes `state` when the command succeeds; values must come from parameters of a closed kind, options, state or replies, never free text |
| `when: <condition>` | (any step) run the step only if the condition is true |

**Never read after a command that does not answer.** If the instrument does
not reply to a command, use `send:` - a `query:` would wait for its timeout
and fail. Check that it worked by reading the value back:

```text
- send: "OUT_SP_1 {temperature_c:.1f}"
- wait_s: 0.1
- query: "IN_SP_1"
  parse: "{value:f} {channel:d}"
  verify: abs(value - temperature_c) <= 0.15
```

A failed `verify` fails the command with what was sent and what was read
back. If a property sends the same read-back (`IN_SP_1` for
`target_temperature_c`), add `read: true` to the step: every message of a
command that acts counts as acting unless the file says it only asks (see
[`extensions`](#extensions)). A run of consecutive send/query steps holds the connection, so that
nothing else is sent in between; waits release it, so that labmux can read
values and stop the instrument while a timed command is waiting. If a command
is cancelled while it runs, labmux sends the `stop` steps; if it fails after
it has sent something, labmux sends what `on_failure:` says (the `stop` steps
by default).

`until:` gives up after `timeout_s` seconds of clock time (the replies count
too, not only the pauses), then fails the command, which is then stopped like
any other failure.

#### Replies and requests

A serial line does not say which reply answers which request: labmux pairs
them by order, and one line too many or too few would leave every later
answer paired with the wrong question - a temperature reported as the
setpoint, silently, for good. So labmux accepts a reply only as the answer to
the request it answers, and after anything unexpected it brings the line back
into step before the next exchange (or takes the device out of service when
the line never comes to rest):

* **After a `send:`** - on a protocol without `queries_end_with` - labmux
  listens for the transport's `resync_settle_s` (0.2 s unless the file or the
  lab sets it; at most 2 s, and 0.5 s in a stop) before it sends anything else, also
  after the last step of a command. A line that *begins* to arrive in that
  time is read to its end, even if it ends later (`-8` now, `5` a moment
  later is still `-85`). If it matches `errors.replies` (NAMUR's `-85`), the
  command fails with that error, named after the message it answers - this
  command, not the next one. Any other line means the file is wrong about
  that message: it *is* answered. The command fails and says so ("use
  `query:` with `expect:`"); nothing more is sent in that exchange. Each
  `send:` therefore takes up to that settle time, and on a real line about as
  long again before the next message, because the transport makes sure the
  line is quiet before it writes after a listen that heard nothing. With
  `queries_end_with` set, sends are never answered, and labmux does not
  listen.
* **Before a query**, whatever arrived unasked is dropped: an answer to a
  `send:` was read right after it, and a late reply was waited out (below), so
  what is left answers nothing that is still asked. On a protocol without
  `queries_end_with`, a line that is still arriving when the query is due is
  read to its end first and dropped whole - otherwise its tail would be read
  as the answer. Every line must end with `read_termination`: a line that has
  begun and does not end within the time limit - line noise, or a prompt
  such as `>` that an instrument prints without a line end - fails the
  request as out of step. An instrument that answers with prompts needs a
  Python driver.
* **A reply that does not fit** - it fails `expect`, `parse`, `verify`, `map`,
  or is an error - ends the exchange with an error, and the line is
  resynchronised (labmux waits until it has been quiet for `resync_settle_s`
  and drops what arrives) before the next request, so that a line meant for
  this request cannot become the answer to the next one.
* **After a reply that never came** (its time ran out, or the request was
  interrupted), labmux waits until the line has been quiet for as long as
  that reply was given before it sends the next message, and drops what
  arrives meanwhile. Once a line of that reply's shape has come - it fits
  the request's `expect:` or `parse:`, or an error rule; most likely it is
  that very reply - the line need only be quiet for `resync_settle_s`. A
  line of another shape (a message the instrument sent by itself) shortens
  nothing: the reply may still come. The same holds for a line that the
  transport dropped while it resynchronised in the meantime - as it does
  before the first message of a stop, which does not wait for the late
  reply: a whole line of the reply's shape dropped there counts as the
  reply, so the error queue after an emergency stop is read without
  waiting for it again. (A `query:` without `expect:` or `parse:` has no
  shape: any line that arrives while labmux waits counts as its reply, but
  nothing the transport dropped does.)
* **A stop holds the line** from its first message to its last, its short
  waits included, so nothing else is sent between two stop messages. A
  property read of the same device that still waits for its answer after
  0.5 s gives way to it (the read fails with "interrupted by a stop"), so a
  silent instrument does not hold the stop up for the read's time limit;
  anything else that holds the line - another device on the same bus - is
  waited for, as long as the lab gives the stop. (If a read was interrupted,
  its answer may still be on its way, and the next request waits for it as
  described above; on an instrument with an error queue the stop may then
  not be confirmed within its time, if that answer does not come soon.)

What this cannot catch: an instrument that answers a `send:` later than the
settle time, or sends an extra line after a query's answer much later than
the answer. Raise `resync_settle_s` in `transport.defaults` if your
instrument is that slow, and write `query:` with `expect:` wherever the
manual says a command is acknowledged. Nor can any driver that pairs replies
by order tell a line the instrument sends *by itself* from an answer when it
arrives after a query was written and before that query's answer: that line
is taken for the answer. After a reply that never came it is the same: a
line the instrument sends by itself that has exactly that reply's shape is
taken for the reply, whether labmux read it or the transport dropped it
while resynchronising. If the real reply then arrives while a stop reads the
error queue, it is read as the queue's answer, and the stop can be reported
as confirmed on the strength of it. And while lines of other shapes keep
arriving, the wait for the late reply starts over with each of them: a
stop's messages still go out at once, but its queries and its confirmation
are held up, and the stop may be reported as not confirmed. An instrument
that sends readings or messages of its own accord must be switched to polled
(query/response) operation; a reply shape that repeats the request (NAMUR's
channel number, checked with `verify:`) catches many such lines. On a
protocol with `queries_end_with`
labmux does not read ahead of a query (some message-based instruments count
a read with nothing to say as an error), so there a line that is still
arriving when a query is written is cut by the transport, and its tail can
be read as the answer.

### Templates: what is sent

A template is the message with fields in braces. A field holds a name (a
parameter, an option or state) or a small calculation, and optionally a
format after a colon:

| template | parameters | sent |
| --- | --- | --- |
| `"SS {temperature_c:.2f}"` | `temperature_c: 37` | `SS 37.00` |
| `"RAT {flow_rate_ml_min * 1000 / 60:.1f}"` | `flow_rate_ml_min: 6` | `RAT 100.0` |
| `"ADR{address:02d}"` | option `address: 7` | `ADR07` |
| `"SPD {speed_rpm:.0f}"` | `speed_rpm: 399.6` | `SPD 400` |
| `"{{literal braces}}"` | | `{literal braces}` |

Formats: `.2f` (two decimals), `.0f`, `d` (whole number; `03d` pads with
zeros), `e` (exponent), `+` (always a sign), widths and precisions of at most
two digits. Numbers are always written out in plain digits (`0.00001`, never
`1e-05`, unless you ask for `e`), and `-0` is sent as `0`.

`d` needs a whole number: `{temperature_c:d}` with `37.5` is refused before
anything is sent, so the loader warns about a `d` field whose expression can
have decimals. Wrap it in `round()` or `int()`: tenths of a degree with a
sign and four digits are `{round(temperature_c * 10):+05d}` (`37.5` ->
`+0375`).

What may reach the wire is deliberately narrow, because a value from an AI
model or a mistyped parameter must never turn into a second command
(`5\nOUTP ON`, `1;*RST`):

* numbers are formatted by labmux;
* true/false and choices are sent as the words you list in `map:`;
* a text parameter can only be sent if its definition is a closed list
  (`enum`) or has a `pattern` (and at most `max_length` characters, default
  256), and even then the message is refused before anything is sent if a
  value contains a control character or a character from
  `forbidden_in_values`;
* a word a file sends (`map:` values, `queries_end_with`) must be written as
  text; quote numbers (`"010"`), because YAML would otherwise change them;
* values read from replies are never sent and never decide what is sent:
  they may be used in `verify`, `result`, `until.done`, `null_when`,
  `value` and `set:` only.

### Expressions

Conditions (`when`, `verify`, `done`, `empty_when`, `null_when`, `require`)
and calculations in templates use a small language: numbers, `'quoted
text'`, names, `+ - * / // % **`, comparisons `== != < <= > >=`, `and`, `or`,
`not`, `a if condition else b`, `true`, `false`, `null`, and these functions:

| function | what it gives |
| --- | --- |
| `abs(x)` | the size of `x` |
| `bit(x, n)` | bit `n` (0 = lowest) of the whole number `x`: `0` or `1` |
| `int(x)`, `int(text, base)` | `x` without its decimals; `int(raw, 16)` reads text such as `1F` in base 2, 8, 10 or 16 |
| `max(a, b, ...)`, `min(a, b, ...)` | the largest, the smallest of up to four numbers |
| `round(x)`, `round(x, n)` | rounded half away from zero: `round(2.5)` is `3`, `round(-0.5)` is `-1` |

Nothing else - no attribute access, no other functions; a function called
with the wrong number of arguments is a load error. A missing optional
parameter is `null`; only `null` and `false` count as false, so `when:
duration_s` means "if duration_s was given" (even `0`). `a or b` gives `a`
when `a` counts as true and `b` otherwise (`volume_ml or 0` is `0` for a
missing volume), `a and b` gives `a` when it counts as false and `b`
otherwise; `not` always gives true or false. A name the expression may not
use is reported when the file is loaded, with the names that are available
there, and so is a calculation with text where a number is needed.

### Patterns: what is read

A pattern describes a reply. Literal text must match exactly; fields
capture parts of it:

| field | matches | becomes |
| --- | --- | --- |
| `{name}` | text up to where the text after the field in the pattern first occurs (to the end, if nothing follows) | text |
| `{name:f}` | a number: `12`, `-0.5`, `+1.25E+01`, spaces around allowed | a number |
| `{name:d}` | a whole number, with optional sign | a whole number |
| `{name:x}` | a hexadecimal number: `1F`, `00a0` | a whole number |
| `{name:w}` | one word (no spaces), up to the text that follows the field | text |
| `{:f}`, `{:d}`, `{:x}`, `{:w}`, `{}` | the same, without keeping it | |

A field takes the reply up to the *first* place where what follows it in the
pattern appears: `{vendor},{model}` reads `A,B,C` as vendor `A` and model
`B,C`. Fields never give back what they took, so matching takes a time
proportional to the length of the reply, whatever the reply. A space in the
pattern matches any run of spaces in the reply, and spaces at either end of
the reply are ignored. Two fields must be separated by some text (a space
counts), and a number field may not be followed by text that could continue
the number (`{value:f}e`). `{{` and `}}` stand for literal braces. Text taken
from a reply is made printable (`\x1b` for an escape character) before
labmux shows it anywhere.

For anything else, write a regular expression between slashes with named
groups: `"/^S\s+(?P<flag>[SD])\s+(?P<value>[-0-9.]+) g$/"`. Its repeats
never give back what they took either (they are *possessive*), so write
them as you would read the reply: `[^,]*,` rather than `.*,` (which labmux
refuses, because `.*` would take the comma too and the pattern could never
match). Allowed are literal characters, `.`, classes such as `[A-Z0-9]`,
`\d \w \s`, groups, `|` and the repeats `* + ? {n} {m,n}`; lazy repeats,
look-arounds, back-references, flags, and a repeated group that itself
repeats or has alternatives (`(a+)+`) are refused.

### `stop`

The steps that bring the instrument to its *safe state*: heater off, output
off, motor stopped - or, for a freezer, keep holding. labmux sends them on an
emergency stop, when a job is cancelled, and when a command fails after it
has sent something (unless the command's `on_failure:` says otherwise). Every
step is sent even if an earlier one fails, and also when the job is
cancelled again while the stop is being sent.

**Closing the lab does not stop instruments.** When a lab shuts down or a
device disconnects, labmux sends nothing: instruments keep doing what they
were doing, so that a long run survives a restart of the software. Stop
what must not run unattended (an emergency stop, or the stop command)
before you close the lab.

A stop is reported as done only when nothing contradicted it: a query whose
reply did not confirm it, an error line in answer to a stop `send:` (a NAMUR
hotplate that answers `-85` to `STOP_1` has *not* stopped heating), or an
entry in the error queue makes the stop fail - with every stop step still
sent - and the emergency stop report says so.

The rules for stop steps (and `on_failure:` steps), checked when the file is
loaded:

* `stop:` has at least one step; `stop: []` is refused with "stop: needs at
  least one step, e.g. [{send: 'OUTP OFF'}] (a file whose commands only read
  may leave 'stop' out)";
* at least one step sends a message for certain (no `when:`);
* a `query:` in a stop must check its reply (`expect:` or `verify:`), so that
  a stop that did not work is reported - and the check must be able to fail:
  an `expect:` that accepts every short reply (`"{x}"`, `"/.*/"`,
  `"/.{0,40}/"` - refusals such as `ERR 7` or `-85` are short) is refused, and so
  is a `verify:` that uses nothing read from the reply (`true`) or is true
  whatever the reply holds (`x == x`). labmux tries a set of very different
  replies and values to decide this;
* no `until:` (stop must not wait for the instrument), and waits only of a
  fixed time; waits add up to at most 1 s, a query waits at most 2 s for its
  reply (less with `timeout_s`), each `send:` counts its listen for a refusal
  (`resync_settle_s`, at most 0.5 s; nothing with `queries_end_with`) and,
  when another message follows it, the quiet the line needs before that
  message (`resync_settle_s` again), and all of it adds up to at most 4 s,
  because the lab gives a device only a few seconds to stop. The check uses
  the file's `resync_settle_s`; a lab configuration that raises it makes
  every stop longer.

### `limits`, `risks`, `escalations`

```text
limits:
  set_temperature: {temperature_c: {min: -20, max: 150}}
risks:
  start_stirring: moderate
escalations:
  set_temperature: [{param: temperature_c, above: 90, risk: high, reason: boiling water}]
```

These make the capability's interface stricter for this instrument. A file
cannot widen a range, lower a risk, or change the risk of a stop command:
each attempt is a load error that names the capability's own limit
(`temperature_c max 4000 is wider than the capability allows (max 3000);
narrow it or delete it`). `labmux spec CAPABILITY`
shows the ranges.

### `extensions`

Commands and properties that no capability defines. They need what a
capability would otherwise provide:

* commands: `description`, `risk` (`safe`, `low`, `moderate` - the default -
  or `high`), `params` (each with `type`, `description` and optionally
  `minimum`, `maximum`, `enum`, `pattern`, `max_length`, `default`,
  `optional: true`, `unit`), and optionally `result` (fields with `value`,
  `type`, `description`, `unit`), `long_running`, `idempotent`,
  `allowed_while_busy`, `always_confirm`, `operator_checks` (what the
  approver must verify in person), `opt_in`, `stop`, `require`,
  `on_failure`, and steps;
* properties: `description`, `type`, `unit`, `enum`, and the keys of a
  property.

Because an extension has no capability to vouch for it, the loader holds it
to the rules a capability would otherwise guarantee:

* `risk: safe` (nobody approves it, and it runs even during an emergency
  stop) is only for commands that read: queries only, no `send:` and no
  `set:`, and the file must say how queries look (`transport.queries_end_with`);
* the same holds for every extension *property*, which is read without
  approval too: the file must have `transport.queries_end_with`, and the
  property's query must end with it. An instrument whose protocol cannot mark
  queries - one that acknowledges commands with `OK`, say - can have the
  properties of its capabilities, but no others; read such a value with an
  extension command (`risk: low` or higher), which a person approves;
* a reading - a property, a command that only reads (`risk: safe`, or a
  capability command such as `read_weight`), the `identify` query sent on
  every connect, the `errors.after_command` query read after every stop -
  may not be a message that the file elsewhere uses to act. Every message of
  a command that acts, of its `on_failure:` and of `stop:` counts as acting,
  whatever checks its reply: `parse:` and `verify:` can acknowledge a start
  as well as `expect:` can. Two things make a message of a command a
  question instead: it ends with `transport.queries_end_with`, or its step
  says `read: true` (a read-back or a status poll, such as `IN_SP_1` after
  `OUT_SP_1 60.0`). `read: true` is refused in `stop:` and `on_failure:`,
  and on a message that the file also sends without it to act;
* an extension may not send a message that a capability command sends,
  because the limits, escalations and risk of that command would not apply;
* `stop: true` (a parameterless, low-risk command that only moves toward the
  safe state) sends only messages that the `stop:` section sends;
* every parameter must be used (see below);
* a long-running command with `until:` gets a time limit from its steps, so
  that the job is not waited on forever.

**Every parameter must be used** - of an extension command, and of a
capability command unless it is listed under `unsupported:`. A parameter that
nothing uses would be offered to callers and silently ignored: the current
limit a power supply never receives, the duration after which a stirrer
never stops. A parameter is used when its value can reach a message that is
sent or a result that is returned:

* a field of a template (`"CURR {current_limit_a:.3f}"`) or a word chosen with
  `map:` - but only if the value can change the message: in
  `{voltage_v + 0 * current_limit_a:.3f}` no value of `current_limit_a` can;
* a `wait_s:` that a message follows (`wait_s: duration_s`, then `send:
  "STOP_4"`): the value decides when the message goes out. A wait at the end
  of a command decides nothing;
* the command's own `result:`;
* a `set:` into state that itself reaches a message somewhere in the file
  (`set: {lim: current_limit_a}` with `"CURR {lim:.3f}"` in another command).
  State that nothing sends does not count, and neither does state that only
  another command's `result:` returns: no instrument receives it;
* for an optional parameter, a `when:` on a step that sends (`send: "STOP_4"`
  with `when: duration_s`): its presence decides whether a message goes out.
  `verify:`, `require:`, and a `when:` alone on a required parameter do not
  count.

labmux's unit rule applies: a number needs a unit suffix in its name
(`speed_rpm`, `volume_ul`, `temperature_c`) or an explicit `unit:`.

```yaml
# labmux-driver
labmux_driver: 1
driver: mylab.peristaltic_pump
description: A peristaltic pump with a direction switch (RS-232). Not yet run against the instrument.
transport:
  defaults: {baudrate: 9600, write_termination: "\r", read_termination: "\r"}
options:
  address: {type: integer, default: 1, minimum: 1, maximum: 8, description: Pump address on the bus.}
state:
  primed: false
capabilities: []
extensions:
  commands:
    prime:
      description: Run the pump until the tubing is full, then stop.
      risk: moderate
      long_running: true
      steps:
        - query: "{address}RUN"
          expect: "OK"
        - until: {query: "{address}FULL?", parse: "{full:w}", done: "full == 'YES'", poll_s: 1, timeout_s: 120}
        - query: "{address}STP"
          expect: "OK"
        - set: {primed: true}
    pump_volume:
      description: Pump a volume in one direction.
      risk: moderate
      require:
        - {when: primed, message: prime the tubing first}
      params:
        volume_ml: {type: number, minimum: 0.1, maximum: 100, description: Volume to pump.}
        direction: {type: string, enum: [forward, reverse], default: forward, description: Pumping direction.}
      steps:
        - query: "{address}DIR {direction}"
          map: {direction: {forward: CW, reverse: CCW}}
          expect: "OK"
        - query: "{address}VOL {volume_ml:.2f}"
          expect: "OK"
    halt:
      description: Stop pumping.
      risk: low
      stop: true
      query: "{address}STP"
      expect: "OK"
stop:
  - {query: "{address}STP", expect: "OK"}
checks:
  - call: prime
    exchange: [["1RUN", "OK"], ["1FULL?", "NO"], ["1FULL?", "YES"], ["1STP", "OK"]]
  - call: pump_volume
    params: {volume_ml: 2.5}
    exchange: []
    error: "prime the tubing first"
  - call: pump_volume
    state: {primed: true}
    params: {volume_ml: 2.5, direction: reverse}
    exchange: [["1DIR CCW", "OK"], ["1VOL 2.50", "OK"]]
  - call: halt
    options: {address: 3}
    exchange: [["3STP", "OK"]]
  - stop: true
    exchange: [["1STP", "OK"]]
```

This pump acknowledges every command with `OK`, so the file cannot say which
of its messages only ask (`transport.queries_end_with` would claim that
commands go unanswered), and it has no extension properties: its pumping rate
(`RAT?`) cannot be offered as a reading that runs without approval. The
lamp controller under [`transport`](#transport), whose protocol marks queries
with `?`, shows an extension property.

### `checks`

Each check does one thing - `call: <command>` (with `params:`), `read:
<property>`, `stop: true` or `identify: true` - against a scripted instrument
that expects exactly the listed `exchange` of `[sent, reply]` pairs (`null`
when the instrument does not answer; quote replies that look like numbers,
`"0"`). A `send:` may be listed with a reply, too: that is the instrument
refusing it (`["STOP_1", "-85"]`), which labmux reads right after the message.
Optionally `options:` and `state:` set up the device first. Then:

* `value:` - the value read (or the identity, for `identify`);
* `result:` - the command's result;
* `error:` - the call must fail, and its message must contain this text;
* `state_after:` - what `state` must hold afterwards, e.g. that a failed
  command did not leave `setpoints_given: true` behind.

A check fails when labmux sends anything not listed, leaves a listed message
unsent (also in a check that expects an error: list the stop steps that
follow a failure), or gets a different outcome. No real time passes during
checks (`wait_s` and `until` do not sleep). Write at least one check per
command and property, and one for each way the instrument reports an error:
they are what the next person relies on.

### What labmux refuses, and why

* Anything that could execute code: there is no way to import, open files,
  read environment variables or run Python from a driver file. YAML tags such
  as `!!python/object`, anchors/aliases (`&a`, `*a`) and merge keys (`<<:`)
  are refused; so are duplicate keys, also when they differ only in how YAML
  reads them (`1` and `01`, `yes` and `true`).
* A file whose commands act on the instrument but has no `stop:`, or whose
  `stop:` cannot be relied on (see [`stop`](#stop)).
* Making the capability less safe: wider limits, lower risks, a stop command
  with a different risk or with escalations, and the indirect ways listed
  under [`extensions`](#extensions).
* A free-text value that could reach the wire or `state`, a true/false value
  without `map:`, values from replies used to decide what is sent, and
  regular expressions that could backtrack.
* A parameter whose value reaches no message and no result (see
  [`extensions`](#extensions) for what counts).
* `maturity: simulated` (a driver file talks to hardware).

Every problem is reported with the file name, its place in the file and its
line, all at once, so that you can fix them in one pass.

### What changed in this version

A file that loaded before may be refused now, or behave differently, for
these reasons. Each is a gap that let a careless or mistaken file make
labmux less safe than its capability says:

* **Replies stay paired with requests.** Before, on a protocol without
  `queries_end_with`, a line the instrument sent in answer to a `send:` was
  kept and read by the next query, and a non-error line (`OK`) was taken as
  the answer to that query - which left every later reply one step behind for
  good. Now labmux listens after each `send:` (see
  [Replies and requests](#replies-and-requests)), a command whose `send:` is
  answered fails, and a reply that does not fit resynchronises the line.
  If your instrument acknowledges a command, write `query:` with `expect:`.
* **A refusal of the last message counts.** An error line in answer to the
  last `send:` of a command - or of the stop section - used to go unread (and
  was then blamed on the next command); the command, or the stop, now fails.
  The shipped NAMUR file's emergency stop no longer reports "stopped" when the
  hotplate answers `-85`.
* **Extension properties need `transport.queries_end_with`**, and the
  `identify` and `errors.after_command` queries may not be messages the file
  uses to act.
* **Every message of a command that acts counts as acting**, also a `query:`
  with `parse:`/`verify:` and an `until:` poll; before, only `send:` and a
  `query:` with `expect:` and no `parse:` did, so a property could send the
  message that starts a measurement and be read, unapproved, during an
  emergency stop. A read-back or status poll that a property also sends says
  `read: true` (the shipped NAMUR file's `IN_SP_x` read-backs do). Capability
  commands that only read (`read_weight`, `read_ph`, ...) are held to the
  same rule as properties.
* **Parameters must really be used**: kept in state that nothing sends, or
  waited for without a message after the wait, or written as `0 * x`, does
  not count.
* **Stop checks must be able to fail**: `expect: "{x}"`, `verify: true` and
  the like are refused.
* **Each `send:` takes up to `resync_settle_s`** (0.2 s by default) on a
  protocol without `queries_end_with`, because labmux listens for a refusal
  (and a refusal that begins in that time counts even if it ends later); the
  stop section's 4 s now also counts the quiet the line needs after each such
  listen, so a stop of more than about ten `send:` steps is refused there.
* **A stop holds the line** for all its steps and waits included, waits for a
  busy line as long as the lab gives it, and interrupts a read of the same
  device that still waits for an answer after 0.5 s: an emergency stop
  during a read of a silent instrument used to send only part of its
  messages.

## The shipped examples

Two complete drivers come with labmux and are good starting points:

* `src/labmux/drivers/definitions/scpi_power_supply.yaml` - a generic SCPI DC
  power supply: identification with `*IDN?`, set commands that never answer,
  the error queue read after every change, `OUTP OFF` as the stop (also after
  a rejected setpoint), and a precondition that refuses to switch the output
  on before setpoints were given. Lab name: `scpi.power_supply`.
* `src/labmux/drivers/definitions/namur_hotplate_stirrer.yaml` - a NAMUR
  hotplate stirrer (IKA RCT digital and similar): 7E1 serial settings,
  requests ending in blank CR LF, channel numbers as options, set commands
  verified by reading back, timed stirring, and state for what the protocol
  cannot report (`null` while unknown). Lab name: `namur.hotplate_stirrer`.

Both are `experimental` and say so; the lines marked `VERIFY` are the ones to
compare with your manual. Neither has been run against a real instrument.

### Before you trust this driver: `namur.hotplate_stirrer`

Work through this with the manual of your model, then try the instrument with
water in a beaker and a person watching.

1. **Line settings.** The file uses 9600 baud, 7E1, and ends each request with
   a blank and CR LF (`" \r\n"`), as documented; several drivers that ran on
   hardware send a plain CR LF. If the instrument does not answer `IN_NAME`
   when it connects, set `write_termination: "\r\n"` in the device's
   `transport:` section.
2. **Channel numbers.** `temperature_channel` (1), `measure_channel` (2) and
   `speed_channel` (4) are those of the RCT digital and the C-MAG HS 7 control.
   `measure_channel` decides which temperature `temperature_c` is: 2 is the
   hotplate surface, 1 the external probe. With the default, the model reads
   the plate, not the medium.
3. **Setpoints.** Set commands are never answered; the driver reads every
   setpoint back (`IN_SP_x`) and fails the command when it differs. It sends
   the temperature setpoint again after `START_x`, because some units are
   reported to reset it to 0: check on yours that the plate heats to the
   setpoint.
4. **Errors.** Older models answer a bad request with `-83` to `-87`; current
   ones stay silent, so a refused request may show only as a time-out or a
   read-back that disagrees.
5. **Heating on or off.** NAMUR has no query for it. The driver remembers what
   it switched since it connected and does not know before that: heating left
   on by someone else is not known to it.
6. **Limits.** The file allows 0 to 310 degC and 50 to 1500 rpm (RCT digital
   values). Narrow both in the lab configuration to your model, vessel and
   medium.
7. **Stop.** `stop` switches heating off first, then stirring. Check that
   `STOP_x` really switches both off on your unit, and that the plate cools.
8. **Connecting** sends only the identification query `IN_NAME`. Pin the model
   with `identity:` in the lab configuration.

### Before you trust this driver: `scpi.power_supply`

Work through this with the programming manual of your supply, then try it with
nothing connected to the output.

1. **Which output.** The driver drives one output with `VOLT`, `CURR` and
   `OUTP` at the root. On a supply with several outputs, check which output
   these address; some need `INST:SEL` first, which this file does not send.
2. **Limits.** The file allows 0 to 60 V and 0 to 10 A. Narrow both in the lab
   configuration to the rating of your output and to what the connected load
   may take.
3. **State on connect.** Connecting sends only `*IDN?`: no `*RST`, no `*CLS`,
   so the supply keeps whatever it was doing, and its output may already be
   on. Read `output_enabled` first. `enable_output` is refused until
   `set_output` has been called since labmux connected.
4. **Errors.** After every command that acts, the driver reads `SYST:ERR?`
   until the queue is empty and expects replies like `-222,"Data out of
   range"` or `+0,"No error"`. Check that your supply answers in that form; a
   rejected setpoint fails the command and switches the output off.
5. **Readings.** `MEAS:VOLT?` and `MEAS:CURR?` answer `9.91E37` when there is
   nothing to measure; labmux treats that as an error, never as a reading.
6. **Connection.** The default is a raw TCP socket on port 5025 with LF line
   endings; `visa` and `serial` are allowed as well. Check the port and the
   line ending your supply uses.
7. **Stop.** `stop` sends `OUTP OFF`. Check that it switches the output off.
8. Pin the exact instrument with `identity:` (vendor, model, serial) in the
   lab configuration.

## YAML pitfalls

* Quote any text that contains `: `, `{`, `#`, or starts with `*`, `&`, `!`,
  `%`, `@` - templates almost always need quotes: `send: "SS {temperature_c:.2f}"`.
* Line endings need double quotes: `"\r\n"`; in single quotes `'\r\n'` is
  four characters.
* `on`, `off`, `yes`, `no` without quotes are true/false in YAML; quote reply
  words in maps: `map: {"ON": true, "OFF": false}`.
* A reply like `0` is a number to YAML; map keys are compared as text, so
  `{0: false}` and `{"0": false}` both work. But YAML rewrites some numbers
  before labmux sees them - `010` is 8, `1_000` is 1000, `1:30` is 90, `1e3`
  is 1000.0 - so such keys, and every word that is *sent*, must be quoted;
  the loader says so when it sees one.

## For tools

`labmux.declarative.driver_json_schema()` returns the JSON Schema of the
format (`labmux spec --out DIR` writes it to `DIR/driver.schema.json`), for editors that
complete and check YAML. The schema describes the shape of a file; the loader
checks the rest. `labmux.declarative.capability_outline("stirring")` returns
the text `spec` prints.
