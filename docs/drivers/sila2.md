# A SiLA 2 server, through a bridge - `sila2.device`

> **Experimental, and a bridge.** This driver passes requests on to a SiLA 2 server that labmux did
> not write and cannot inspect. It has never been run against a real SiLA 2 instrument or against a
> SiLA 2 server written by anyone but the labmux test-suite. It was run only against small servers
> built with the same library it uses (`unitelabs-sila` 0.14.2), on one computer. Work through
> [Before you trust this bridge](#before-you-trust-this-bridge) with your instrument before you let
> a model near it.

Source: `src/labmux/drivers/sila2_bridge.py` (driver `Sila2Device`, the `fetch` command).
Tests: `tests/test_driver_sila2.py`, with the test server in `tests/sila_server/`.
Extra: `pip install 'labmux[sila]'` (the library `unitelabs-sila`, imported as `sila`).

## What it reaches

[SiLA 2](https://sila-standard.com) is a laboratory standard for instrument interfaces. A SiLA 2
server - built into an instrument, or a gateway PC in front of one - offers *features*. Each
feature is described by an XML *feature definition* (FDL) that lists its commands, properties,
metadata and errors. A command is *unobservable* (one request, one answer) or *observable* (it
runs, reports its status and progress, and delivers its answer at the end).

This driver turns the features of one server into labmux commands and properties of one device.
It does not know what any of them do. Everything it says about them comes from the feature
definitions, which come from the instrument's vendor.

## How it works: the interface is pinned

The device's interface is not discovered when labmux starts. You fetch the feature definitions
once, read them, and name the directory in the configuration. From then on:

* the device's commands and properties are built from those files when labmux starts, without a
  connection, so the site's `limits`, `risks` and `enable` apply as for any driver;
* when the device connects, labmux asks the server for its features and their definitions and
  refuses to go into service (`identity_mismatch`) if a single feature was added, removed or
  changed. A firmware update therefore cannot change what a model may call: you fetch again,
  review again, and replace the directory;
* the comparison is repeated after every reconnect labmux sees (see
  [Reconnects](#reconnects));
* the library's FDL parser is given your files only, never a definition from the server. One
  thing does touch the server's text before labmux does: the library checks each reply against
  the FDL XML schema. When this was probed during review, that check fetched nothing from the
  network (no external entity, DTD or schema location) and an entity bomb was stopped by the XML
  parser's own limit; if the check fails, the connection is refused with an ordinary error.

### Fetch and review

Fetch the definitions into a new, empty directory. With TLS (the normal case), give the server's
CA certificate, or its self-signed certificate, as a PEM file:

```bash
python -m labmux.drivers.sila2_bridge fetch --host 192.0.2.10 --port 50052 --ca-file /etc/labmux/sila/shaker-ca.pem --out /etc/labmux/sila/shaker-features
```

For a server without TLS on an isolated network:

```bash
python -m labmux.drivers.sila2_bridge fetch --host 192.0.2.10 --port 50052 --insecure --out /etc/labmux/sila/shaker-features
```

The command writes one file per feature (`<originator>_<category>_<Feature>_v<N>.sila.xml`) and
prints the server's name and UUID, each feature with its commands, properties and metadata, which
features are SiLA core features, and notes (for example a `Schema` constraint that was removed, or
a pattern that labmux will not check, see below). It then shows what labmux would offer from these
files with default options - command names with their risk, properties, members left out and why -
and the findings of labmux's lint over the generated interface.

It writes nothing unless every definition is sound: none larger than 512 KiB, none that declares a
DTD or an entity, none the library cannot read, no malformed identifier, and each definition must
describe the feature the server reported it for.

Then read every file. For each command, decide whether you want a model to have it at all
(`expose`), how dangerous it is (`risk`), and which commands stop the instrument
(`stop_commands`). The descriptions in the files are what the model will read; if a description is
wrong or missing, the model will be wrong too.

## Configuration

A complete device entry. It was loaded with `load_config` and `build_lab` in simulation by the
test-suite (`test_the_documented_lab_entry_builds_in_simulation`), with the feature directory of
the test server in place of the one named here:

```yaml
devices:
  shaker_1:
    driver: sila2.device
    name: Orbital shaker (SiLA)
    identity:
      server_uuid: 8e7c4f2a-0b1d-4c3e-9f5a-6d2b1a0c9e8f   # printed by fetch
    options:
      host: 192.0.2.10
      port: 50052
      features_dir: /etc/labmux/sila/shaker-features
      ca_file: /etc/labmux/sila/shaker-ca.pem
      expose: [ShakerController, IncubationService.Incubate]
      risk:
        ShakerController.StartShaking: high
      stop_commands: [ShakerController.StopShaking]
      metadata_files:
        SampleStore.OperatorBadge: /etc/labmux/secrets/operator-badge
    limits:
      shaker_controller_start_shaking: {speed: {max: 1500}}
```

Options. `features_dir` and `ca_file` may be relative in a lab configuration file: they are taken
relative to the file. A driver built in Python needs absolute ones, and the paths inside
`metadata_files` must always be absolute (the configuration does not resolve values inside a
mapping).

| Option | Default | Meaning |
|---|---|---|
| `host`, `port` | required | Address of the SiLA 2 server. |
| `features_dir` | required | The reviewed feature definitions (`*.sila.xml`). |
| `tls` | `true` | `false` only for a server on an isolated network; the device description then says "UNENCRYPTED". |
| `ca_file` | required with TLS | PEM file with the server's CA or self-signed certificate. It must hold a certificate: an empty file is refused. A certificate the server offers is never trusted on first use. |
| `expose` | everything that is not core | `Feature` or `Feature.Member` entries to offer to callers. |
| `risk` | `moderate` (`high` with `no_software_stop`) | Your classification of commands: `Feature.Command: safe / low / moderate / high`. |
| `stop_commands` | none | Parameterless, unobservable commands that `stop()` calls in order. |
| `no_software_stop` | `false` | Acknowledges that labmux cannot stop this device. Only accepted when there is neither a cancel controller nor a stop command. |
| `metadata` | none | Metadata values, `Feature.Metadata: value`. Not for secrets. |
| `metadata_files` | none | Metadata read from files at connect, `Feature.Metadata: /path` (tokens, lock identifiers). |
| `connect_timeout_s` | 5 | How long to wait for the server when connecting. |
| `call_timeout_s` | 30 | Time limit of each request (not of an observable command's run). Also how long an observable command's status may stay silent before labmux asks the server whether it is still there. |
| `stop_call_timeout_s` | 3 | Time limit of each request that stops or cancels (`CancelAll`, `CancelCommand`, each stop command), and of the wait for the server to report cancelled executions as ended. |
| `cancel_wait_s` | 5 | How long a cancelled observable command waits for the server to report its end. |
| `max_binary_bytes` | 65536 | Largest binary value returned; arguments are limited to this and to 2 MiB. |
| `max_text_chars` | 4000 | Longest string returned in a result; longer ones are cut and marked. |
| `time_scale` | 1 | Simulation only: how much faster a simulated observable command runs. |

Pin the server with `identity: {server_uuid: ...}`: the driver reports `server_name`,
`server_type`, `server_uuid`, `server_version` and `server_vendor_url`, and labmux refuses a server
whose UUID differs. A value the server reports in a form the standard does not allow (a type or URL
that breaks its pattern) is left out; a pinned `server_uuid` that cannot be read keeps the device
out of service.

`stop()` fits its steps into the time the lab gives a stop: the steps - `CancelAll`, each stop
command, the wait for cancelled executions - share nine tenths of the lab's `stop_timeout_s` (10 s
by default), each at most `stop_call_timeout_s` and at most its share of what is left (but never
less than 0.1 s, so that every step is still sent). With the defaults and one stop command nothing
is shortened (3 s each, 9 s in all); with more stop commands, or a smaller `stop_timeout_s`, the
steps get less time each rather than the stop being cut off by the lab.

## What a model can and cannot do

**Names.** `Feature.Command` becomes `<feature>_<command>` in snake_case:
`ShakerController.StartShaking` is `shaker_controller_start_shaking`, its parameter `Speed` is
`speed`; properties, response fields and fields of structures likewise. Each feature is a
capability `sila2_<feature>`. If two members would get the same name, or a name of a standard
labmux command or property (for example `start_shaking`), the configuration is refused; leave one
out with `expose`. A member whose name would be longer than 64 characters is left out, with a note.
Two features with the same identifier (two major versions, two vendors) cannot be told apart by
this bridge: such a directory is refused. (Two core features of one name, such as two versions of
the lock controller, are accepted, since core features are never offered; the options then cannot
name them.)

**Can:** call the exposed commands with arguments that pass the checks below, read the exposed
properties, and follow observable commands as jobs (status and progress come from the server).

**Cannot:**

* reach any SiLA core feature (`org.silastandard/core...`: the SiLA service, which can rename the
  server; locking; authorisation; cancelling; pausing; simulation mode; error recovery). labmux
  uses the cancel controller itself, for stop and cancellation;
* pass metadata (lock identifiers, access tokens): only the configuration provides it;
* reach a member that uses the SiLA type `Any`, or a data type that contains itself: it is left
  out, with a note (an error if you name it in `expose`);
* see a command it was not given: the interface is the pinned files narrowed by `expose`.

**Arguments** are checked before anything is sent, in three steps: against the JSON Schema
generated from the definition (with `additionalProperties: false`, because the library would
silently drop unknown names), by a strict conversion (dates, times and timestamps in ISO 8601 with
a UTC offset, binary as base64), and by the library's own offline check, which covers what JSON
Schema cannot say exactly (date ranges, binary lengths, patterns of fixed format).

**Patterns.** A SiLA `Pattern` constraint is a regular expression written by the other side, and
the library matches it with Python's backtracking engine inside labmux's event loop - against a
caller's argument before sending, and against the server's values on the way back. On a pattern
such as `(a+)+b` that engine needs twice as long for every further character: hours for forty,
during which no device and no emergency stop would be served. So labmux lets the library match
only patterns of fixed format - no open-ended repetition (`*`, `+`, `{2,}`), no repeated groups,
few alternatives - such as `[A-Z]{2}[0-9]{4}` or a UUID. Any other pattern stays in the parameter's
description for the caller to read, is listed as a note by `fetch`, and is checked by the server
only. The same goes for a pattern the library cannot compile.

**Values:**

| SiLA | JSON |
|---|---|
| String, Integer, Real, Boolean | string, integer, number, boolean |
| Binary | base64 string; results at most `max_binary_bytes`, arguments also at most 2 MiB |
| Date | `"2026-01-31+00:00"` |
| Time | `"14:05:00+01:00"` |
| Timestamp | `"2026-01-31T14:05:00+01:00"` |
| Structure | object with snake_case field names |
| List | array |
| Constrained, custom types | the underlying type, with the constraints JSON Schema can state exactly |
| Any | not supported |

**Binaries.** A result above 2 MiB reaches the client by SiLA binary transfer. The server
announces its size first; if that is more than `max_binary_bytes`, labmux refuses it before
downloading anything (the command has acted all the same, and the error says so). Arguments above
2 MiB would need a binary upload, which this bridge does not do: they are refused before anything
is sent.

**Units.** SiLA units are not converted and not guessed. A unit constraint is shown as the server
declares it, in `x-unit` and in the description ("[unit: rpm, as declared by the SiLA feature]").
A number without a unit says "(the SiLA feature declares no unit)". The bridge runs labmux's own
lint over what it generates; numbers without a unit appear there as findings (`device.findings`),
and `labmux check` / `labmux.testing.check_driver` report them as errors: they are the server's
definitions, which the bridge passes on as they are (the test server's `SampleCount`, a sample's
`Volume` and the `AcceptedSpeed` result declare none, and the conformance test expects exactly those
findings).

**Hostile text.** Descriptions, error messages and strings in results are stripped of everything
unprintable - control characters, terminal escapes, direction overrides, zero-width and invisible
"tag" characters - and cut to a bounded length; configured metadata values are blanked out of
every message, also when the server echoes them with such a character in the middle. Results are
checked against their declared schema. A value that does not fit the pinned definition is an
error ("its answer does not fit the pinned definition"), not a result.

## Risks and their defaults

| What | Default risk | Why |
|---|---|---|
| Property reads | safe | A SiLA property read has no effect by definition. |
| Commands | moderate | labmux cannot know what a command does. |
| Commands with `no_software_stop` | high, with checks for the approver | Nothing in software can stop the device. |
| Commands in `risk` | your classification | The configuration file is trusted. |
| `stop_commands` | low, never held back | Stop commands bring the instrument towards its safe state. |

A site's `risks:` can only raise these, as for every driver. Raise every command that moves,
heats or opens something to `high`.

## What stop does and does not do

`stop()` (emergency stop, `stop_device`, a cancelled or timed-out job) does, in order:

1. if the server implements the cancel controller (`org.silastandard/core.commands/CancelController/v1`),
   it calls `CancelAll`, which cancels every running execution on the server, including ones
   started by other clients;
2. it calls each of `stop_commands`, in order;
3. if `CancelAll` answered, it waits - at most `stop_call_timeout_s` - for the server to report
   the end of every execution labmux started.

Each request has its own time limit, `stop_call_timeout_s` (3 s by default, shortened to its share
of the lab's `stop_timeout_s` where needed; see above), so that a step that gets no answer cannot
keep the next one from being sent.

It returns normally only if every step was confirmed by the server and nothing labmux sent may
still be acting. It raises (`device_error`, "did not confirm a safe state", with a hint for the
person at the bench) when:

* the cancel controller refused or did not answer;
* a stop command failed;
* the server has not itself reported the end of an execution labmux started. The answer to
  `CancelAll` alone is not taken for that: the standard obliges a server to report a cancelled
  execution as finished, and labmux waits for that report;
* an observable command is still running and there is no cancel controller;
* the start of an observable command was never answered (a time-out, a lost connection) and there
  is no cancel controller: the server may be running it, and without its execution id nothing can
  cancel it. (With a cancel controller, the answer to `CancelAll` is all the confirmation there
  can be for such an execution, and labmux accepts it);
* there are no stop commands and an unobservable command that acts has been sent. A command such
  as `StartShaking` returns at once while the instrument goes on shaking, and nothing in SiLA says
  when that ends;
* labmux has no connection to the server while any of the above is still open ("not connected ...
  may still be acting").

These books are cleared only by a new, successful connection: labmux assumes that an operator who
reconnects a device has looked at it. A reconnect that fails clears nothing.

With `no_software_stop: true` there is nothing to call: `stop()` returns while nothing has been
sent and raises after a command has been sent, unless it was an observable command whose end the
server reported. The device description says "labmux CANNOT STOP THIS DEVICE". Someone must be
able to reach the instrument's own stop button.

**Cancelling an observable command** (cancelling its job, or its time limit) sends `CancelCommand`
for that execution (time limit `stop_call_timeout_s`) and waits up to `cancel_wait_s` for the
server to report it finished; then the lab calls `stop()`. Whether the server confirmed shows in
the job: `error.details.device_stop.outcome` is `stopped` only if it did; otherwise the job's
error says "DID NOT CONFIRM A SAFE STATE". Without a cancel controller, observable commands are
not cancellable: their description says so.

**Unknown outcomes.** A request that was sent and timed out, or whose connection broke, fails
with `outcome_unknown` (labmux's `OutcomeUnknownError`), "outcome unknown", `retryable: false`.
Nothing is sent again automatically (gRPC's own retries are switched off). Under a lab the device
is then out of service until an operator has looked at the instrument and reconnected it. Read the
device's properties to find out what happened.

While an observable command runs, labmux follows the server's status stream. If nothing arrives
for `call_timeout_s`, it asks the server a question (its UUID); if that gets no answer either, the
job ends "outcome unknown" - about two `call_timeout_s` after a cable was pulled - instead of
showing "running" for ever. The execution stays on labmux's books until the server reports its
end.

## Reconnects

gRPC reconnects on its own after a connection is lost, and tells nobody. What answers then may be
the same instrument with other firmware, or another instrument at the same address. So labmux
watches the connection, looks at it before and after every request, and counts every request that
failed for lack of one. Once the connection has been seen away from "ready", the next request
first compares the server again: its UUID, its list of features and every definition. If anything
differs, the request is refused (`identity_mismatch`), nothing more is sent, and the device is out
of service until an operator reconnects it. gRPC also closes a connection that has been idle for
long (30 minutes by default); the same comparison then runs before the next request.

Two limits, stated plainly:

* gRPC does not say which connection carried a request, and it moves a request that it has not
  yet put on the wire to the new connection. A request made in the very instant in which the
  connection is replaced can therefore reach the new server once, before anything was compared.
  labmux notices afterwards: that request ends "outcome unknown" (never as done), and the server
  is compared before the next one. This needs the new server to answer at the very moment the old
  connection ends - a fail-over pair or a relay, rather than one instrument that restarts, which
  is unreachable for a while and is compared when it is back. In a review probe that swaps the
  server behind a relay and sends a command in the same instant, up to a third of those commands
  reached the new server; none was reported as done.
* `stop()` and the stop commands are sent without this comparison: a stop is not held back.

A server that closes its connections on a schedule (a maximum connection age) causes a fresh
comparison each time, and a request that meets the closing connection ends "outcome unknown"
rather than being repeated behind your back. We have not seen how real servers behave here.

## Metadata

SiLA metadata accompanies calls: lock identifiers, access tokens, operator ids. Which calls need
which metadata, the server says at connect. Values come from the configuration only - `metadata`
for plain values, `metadata_files` for secrets (one value per file, trailing newline removed). A
call that needs metadata nobody configured is refused when it is submitted, before anyone is asked
to approve it, and nothing is sent. The cancel controller and the stop commands are called with
the metadata the server asks for; if a value they need is not configured, `stop()` could never be
confirmed, so the device does not go into service. The server's metadata is sent only with the
calls the server says it affects.

## TLS and the network

* `ca_file` is required unless `tls: false` is set. labmux does not use SiLA discovery (mDNS) and
  never trusts a certificate the server offers on first use.
* `ca_file` must hold a PEM certificate. An empty file is refused: gRPC treats an empty CA like
  none at all and would fall back to the system's certificate authorities.
* A server that is not running and a TLS mismatch look the same from the client: both end in "no
  SiLA 2 server answered ... within N s", and the hint names both causes.
* gRPC checks the server's certificate against the host name or address you configured. SiLA
  certificates often carry only the common name `SiLA2`; if the certificate has no subject
  alternative name for your address, the connection fails. Overriding the expected name is not
  supported yet.
* A proxy named in the environment (`https_proxy`, `http_proxy`, `grpc_proxy`) is not used. gRPC
  would otherwise send the connection - with `tls: false` in plaintext, tokens included - to that
  proxy.
* `Schema` constraints in a definition are removed before the library reads it. The library would
  fetch a schema URL while parsing (requests from the lab host to an address the server chose),
  and an inline XML schema can import others by URL. The value is still checked as a string or
  binary of its type; the schema itself is not applied. `fetch` lists every removal.
* Definitions that declare a DTD or entities are refused: the library hands them to Python's expat
  parser, which expands entities (the library's `forbid_*` settings have no effect there; the
  test-suite shows it).

## Simulation

With `simulate: true` no server is contacted. The interface is built from `features_dir` as
usual; commands check and convert their arguments exactly as for real (including the library's
offline check) and return placeholder values that match their declared results (zeros, empty
strings, the first allowed value, the Unix epoch for dates). Observable commands report progress
for a second, divided by `time_scale`. Properties read as placeholders. The device description says
"SIMULATED: no SiLA server was contacted". This rehearses the *call sequence* - names, arguments,
approvals, jobs - not the instrument.

## What was verified, against what

| Checked | Against |
|---|---|
| Fetch, pin, connect, compare | Servers built with `unitelabs-sila` 0.14.2's server API in the test process (`tests/sila_server`), on 127.0.0.1, Python 3.13.18, grpcio 1.86.0. |
| Unobservable and observable commands, progress, properties (also observable), structures, lists, binary, dates, timestamps | The same servers, with four feature definitions written for the tests. |
| Cancellation, `CancelAll`, a refused cancellation, a cancel controller that does not answer, one that answers and cancels nothing, metadata on its calls | A minimal cancel controller written for the tests from the standard's feature definition. |
| Defined and undefined execution errors, a call that hangs (unknown outcome), an answer that does not fit the definition | The same servers, some with the library's own checks switched off. |
| A cut connection, a connection that goes silent, a server replaced behind a reconnect (other firmware, another instrument) | A TCP relay between bridge and server that the tests cut, stall or re-plug. |
| Metadata and its "affects" list | A metadata defined in a test feature. |
| TLS with a pinned self-signed certificate; the wrong certificate; a certificate for another address; plaintext against TLS; an empty CA file | Self-signed certificates made with the library's `create_certificate` (needs `cryptography`). |
| A proxy in the environment | A listener standing in for the proxy; it must receive nothing. |
| A binary result of 5 MiB (binary transfer), with and without room for it | The same servers. |
| A changed, an added and a missing feature | Servers started with modified definitions. |
| Hostile definitions (entities, 600 kB, schema URL, `Any`, colliding and over-long names, two features of one name, a type that contains itself, patterns that never end, invisible characters) | Files written by the tests, and a server made to send them. |
| Simulation, the configuration above, `labmux.testing.check_driver` | No server. |
| Loading the standard's own feature definitions (39 files of `sila_base`) | Once, in simulation, during review; not part of the test-suite. 37 loaded; `ParameterConstraintsTest` is refused because the library cannot read `-1e3` as an integer bound. |

Not verified at all: any real SiLA 2 instrument; any server written with another implementation
(the reference `sila2` package, C#, Java, vendor gateways); the real core cancel controller,
lock controller and authorisation service; servers on another host; mutual TLS; how real servers
report progress (0 to 1 is assumed; anything outside is ignored). The client library is the same
as the server library in every test, so a misunderstanding of SiLA shared by both would not show.

## Not supported yet

* **Standard capabilities.** A SiLA shaker appears as `shaker_controller_start_shaking`, not as
  the standard `shaking` capability. Doing that would take a mapping in the configuration from
  each standard command to a SiLA command, with parameter renames and unit conversions written
  down by a person (for example `start_shaking.speed_rpm -> ShakerController.StartShaking.Speed`,
  checked against the unit the feature declares), and a check at load time that the mapped
  members exist and their types fit. It is deliberately left out of v0.1.
* Intermediate responses of observable commands are not passed on (only status and progress).
* Observable properties are read once, not subscribed to.
* Lifetime of executions: a result the server has already discarded fails as an error.
* Binary arguments above 2 MiB (SiLA binary upload; with `unitelabs-sila` 0.14.2 the upload was
  refused by the library's own server in our test), the `Any` type, mutual TLS, overriding the
  TLS host name, discovery.
* Two features with the same identifier on one server; member names longer than 64 characters.
* Checking open-ended `Pattern` constraints on the lab host (see Patterns above).
* Stop commands that are observable or take parameters.
* Locking: a lock identifier can be sent as metadata, but labmux does not take or release locks.
* Programs that open and close several event loops: gRPC reports the end of a wait on a channel
  only some time after the channel was closed; disconnect devices and give it a moment before a
  loop is closed (the test-suite runs this driver's tests in one loop for that reason). A labmux
  process has one loop and is not affected.

## Before you trust this bridge

With the instrument on the bench and nothing valuable loaded:

1. Read every feature definition you pinned. Remove what a model should not have (`expose`).
   Classify every command (`risk`); raise to `high` whatever moves, heats, opens or doses.
2. Find the instrument's stop commands and list them in `stop_commands`. Call `stop_device` while
   each kind of command runs and watch the instrument: does it stop? How long does it take?
3. If the server has a cancel controller, cancel a running observable command and check that the
   instrument really stops, not only the execution, and that labmux reports "stopped" (the server
   must report the cancelled execution as finished; if it does not, labmux will say that the stop
   was not confirmed).
4. Check what the server's progress values look like (0 to 1, or percent).
5. Check that the units in the descriptions are what the instrument means.
6. Pull the network cable while an unobservable command runs, and again while an observable one
   runs: both jobs must end "outcome unknown", and nothing must be sent again.
7. Restart the server while labmux stays connected, then send a command: labmux must compare the
   server first (watch the server's log for the definition requests).
8. Pin the server's UUID in `identity`. Fetch again after every firmware update and compare the
   files with the old ones before you replace them.
9. Keep the server on a network that only the lab's machines can reach, with TLS on.
