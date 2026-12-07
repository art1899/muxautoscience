# Changelog

All notable changes to labmux are recorded here, one section per release, newest first, in the
form of Keep a Changelog. Version numbers follow Semantic Versioning; until 1.0, a minor version may
change interfaces.

## Unreleased

The first version, to be released as 0.1.0; it has not been released yet. Alpha: the tests run
against simulators, protocol emulators and fakes; no driver has been run against its instrument,
and nothing in the tests contacts the Anthropic API. What it leaves out:
[docs/roadmap.md](docs/roadmap.md).

### Open before the first public release

Only the maintainers can supply these, and each is needed before the first public release:

- A private contact for conduct and security reports: an address, or the repository's private
  advisory form once it is enabled, in [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) and
  [SECURITY.md](SECURITY.md), which say that there is none yet, and in the README.
- The project's URLs for the package metadata: `[project.urls]` in `pyproject.toml` (home page,
  source, issues, security policy, changelog) and the repository URL in
  [CITATION.cff](CITATION.cff), with `date-released` set when 0.1.0 is tagged.
- Absolute links in the README, which becomes the package index's project page: its relative links
  (to SAFETY.md, the documentation, LICENSE) do not resolve there.

### Not done before this state was published

This state was published early, for a demonstration. Left out, and to be done before a release:

- **Acceptance on Python 3.11 and 3.12.** The whole suite ran on Python 3.13. On Python 3.11 the
  front-end tests and a run against the lowest declared dependency versions passed on an earlier
  state of the tree; the suite was not run on 3.11 or 3.12 after the last changes (saved
  automations, the console's public address, the Codespaces set-up).
- **Independent verification of the last changes** was cut to one short pass. The two full
  verification passes planned for the last fix round (core; drivers, front ends and
  documentation) were stopped a few minutes in.
- **A clean-up of the sources.** Some test files are still named after the order in which they
  were written (`tests/test_hardening_wp*.py`, `tests/test_core_*.py`, `tests/test_final_*.py`)
  and some comments and test names refer to review findings by their working ids; the names should
  say what is tested.
- **labmux's own Claude client against the live API.** The Claude backend
  (`labmux.agent.anthropic`) was exercised against a fake transport only and has not been run
  against the API. The recorded walkthrough has Claude's answers, but they reached the console
  through a bridge made for the recording, not through this backend.
- **The browser demonstration with a real Claude.** No conversation answered by Claude through the
  page's chat on claude.ai is recorded, and the authors have not checked the chat in a visitor's own
  copy (claude.ai's "duplicate"); the copy published on claude.ai is put up by hand and can lag
  behind the repository
  ([docs/browser-demo.md](docs/browser-demo.md#what-has-been-tried-and-what-has-not)).
- **Windows and macOS on a lab computer.** The suite passes on GitHub's Windows and macOS runners;
  neither ran against real serial or VISA hardware, and nobody has run a bench from either
  ([docs/faq.md](docs/faq.md#does-it-run-on-windows)).

### Added

**The standard** (`SPEC_VERSION` 1)

- 32 capabilities, from `absorbance_reading` to `weighing`: commands and properties with units in
  their names and in their schemas, ranges, a risk level per command (`safe`, `low`, `moderate`,
  `high`) and stop commands. Reference: [docs/capabilities.md](docs/capabilities.md).
- A lint that holds capabilities and driver commands to the naming and unit rules (`labmux.lint`).
  A capability a plugin brings is linted against the standard library when a lab is built and when
  a driver is checked (`lint_driver_capabilities`): a member that a standard capability also
  defines, or a reused capability id, refuses the device; warnings become lab warnings. It warns
  about an escalation that covers one alternative parameter of a group but not the others, and
  about a parameter that takes text, a list or a map without a bound.
- Standard parameters that name things are bounded (names and slots at most 100 characters,
  program names and run labels 200; `start_program.parameters` at most 50 plain settings), with the
  types in `labmux.capabilities.types` (`Name`, `Label`, `ProgramSetting`, `ProgramSettings`).
- Optional properties that let a caller confirm a state: `lid_temperature_c` (thermocycling),
  `occupied_locations` and `gripper_labware_types` (labware transport), `current_optical_channel`,
  `current_objective`, `focus_z_mm` and `stage_well` (imaging).
- `labmux spec` exports capabilities, tools and schemas as JSON.

**Drivers and simulation**

- `Device`, the base class of every driver, with `limits`, `risks`, `escalations`, identity pinning
  and a mandatory `stop()`; drivers declare their maturity. `simulated` is reserved for labmux's own
  simulators (transport-less `SimDevice` subclasses), and whether a device is simulated follows from
  how it was built, never from the maturity its class declares. `transport_types` restricts the
  transport types a driver works with, for devices built from a configuration and in Python.
  `connect_effects` says what connecting does to the instrument beyond identifying it; it is shown
  by `describe_device` and before `labmux check --connect` asks for confirmation, and the NE-1000,
  Mettler-Toledo and PyLabRobot drivers declare it. A class without a `driver` name of its own is a
  base class; a driver may not use the registry name of another registered driver.
- Declarative drivers: a driver for a line-based instrument as a YAML file
  ([docs/declarative-drivers.md](docs/declarative-drivers.md)). Every message of a command that
  acts counts as acting, unless it ends like a query or its step says `read: true`; such a message
  may not be sent by a property or a reading. `transport.types` restricts the transport types and
  accepts registered plugin names. After a reply that never came, only a line of that reply's
  shape counts as the reply, also one the transport dropped while it resynchronised: an emergency
  stop that interrupts a query is confirmed within a second instead of failing with "the
  instrument's error queue could not be read".
- Drivers, all `experimental`: `mettler.sics_balance` (Mettler-Toledo MT-SICS levels 0 and 1),
  `newera.ne1000` (New Era NE-1000 syringe pumps), and two YAML drivers, `namur.hotplate_stirrer`
  and `scpi.power_supply`.
- Bridges, all `experimental`: `opentrons.robot`, `opentrons.temperature_module` and
  `opentrons.heater_shaker` (the Opentrons robot HTTP API), `sila2.device` (a SiLA 2 server, through
  `unitelabs-sila`; run only against test servers built with that library),
  `pylabrobot.liquid_handler` (PyLabRobot 0.2 liquid handlers).
- A simulator for every capability, 28 simulated instruments (`sim.*`), and generic twins that
  simulate a driver without an emulator of its own. List: [docs/drivers/index.md](docs/drivers/index.md).
  Simulators size their models from the driver's own limits (`labmux.sim.limits`), never from a
  site's. `sim.incubator` takes `initial_temperature_c` and `initial_co2_pct`; the simulated
  centrifuges refuse a new run while their rotor turns (`device_busy` while a command drives it,
  `interlock` while it brakes).
- Transports `tcp`, `serial` (pyserial), `visa` (PyVISA) and `http` (httpx2). A serial device
  without pyserial is refused when the lab is built (`labmux check` names the extra to install).
  `BaseTransport.type_name` records the type the configuration chose;
  `labmux.transports.base.settings_named` lists the settings a transport class takes.
  `StreamTransport.resync_mark()` and `dropped_in_resync()` tell what a resynchronisation threw
  away; `_discard_input` and `_resync` return the bytes they dropped (`None`: cannot tell).
- A conformance kit for drivers and simulators (`labmux.testing`, `labmux check --driver`). It
  names its device after the driver (`acme.bath` becomes `acme_bath`); an `identify()` that raises,
  a transport plugin that leaves out an abstract method and an entry point whose module is missing
  are reported in words that name the driver, the class or the distribution.

**The lab and its safety pipeline**

- `Lab`: every request from every front end goes through one pipeline - schema and limit checks,
  risk with escalations, the safety rules (emergency stop, deny list, rate limits, interlocks,
  repeated requests, a site's own rules, then risk and approval), a check that the device is
  connected, human approval, then the command as a job.
- A safety policy in the configuration: `confirm_at`, standing approvals, deny rules, interlocks,
  supervision of experimental drivers, a cap on what an MCP client's dialog may approve, rate
  limits for actions and, much higher, for read-only commands, and a floor of free space on the
  state directory's volume that keeps room for stops (`min_free_state_mb`); per device, `limits`,
  `risks` and `escalations`; a review of the policy next to the devices, which refuses what can
  only be a mistake and warns about what may be one. A limit or escalation on one of two
  alternative parameters (a spin by speed or by force) is refused unless every alternative has
  one. Read-only commands have their own limits (`max_readings_per_minute`, and per session
  `max_readings_per_minute_per_session`, by default half of it); a refusal carries
  `details.counts: "readings"`. Below `min_free_state_mb` every request but a stop is refused
  (`audit_unavailable`).
- The configuration file is read strictly: a key written twice is refused with both line numbers,
  an unknown key gets a suggestion, the format key must be the number 1 (`labmux: "1"`, `true` and
  `1.0` are refused), a device id may not contain `__` or end with `_` (`__` separates device and
  command in the per-device tool names), and `build_lab(strict=False)` (used by `labmux devices` and
  `labmux describe`) lists a device that cannot be built as out of service (`UnbuiltDevice`)
  instead of refusing the lab.
- Jobs with progress, cancellation and time limits; protocols (`run_protocol`): several steps
  checked as a whole, approved once and run in order. A protocol step is checked for repeats like a
  single command, and a plan that repeats an acting step of its own (less than
  `duplicate_window_s` of fixed waits apart) goes to a person once, also under standing
  approvals. A queued command's job says what it waits for. A successful stop command also withdraws the queued commands of its capability on the
  device.
- An emergency-stop latch that anyone can engage, that is kept on disk across restarts - on a full
  disk too, written over the old file or by emptying it, and the stop's summary says when it was
  saved only in part or not at all - and that only a person can reset. A lab that starts with the
  latch engaged connects no device; the reset connects them. Before a person confirms the reset,
  the console, `/reset` in the chat and `labmux estop reset` list every device it will connect with
  what its driver declares connecting does (`Lab.held_back_effects`,
  `labmux.lab.connect_effects_line`; under `emergency_stop` in `get_lab_status`: `held_back` and
  `engaged_before_start`), and the console says that no device was stopped by its process when the
  stop was engaged before the lab started. No front end reconnects a single device; every hint
  that sends someone to reconnect one says what does it (a restart of labmux, or
  `Lab.connect_device` from Python).
- An append-only, hash-chained audit log with anchors (`labmux audit verify`). The first record
  of a new log is anchored at once, and `anchor_every` counts from the last anchor. The lab's own
  log without an anchor file is reported "NOT VERIFIED" (exit status 1), and the lab warns about it
  when it starts; a copy checked with `--file` and no anchors is intact with a warning.
- Public names for what the pipeline checks: `Lab.check_space`, `EmergencyStop.survives_restart`,
  `SafetyPolicy.session_readings_per_minute`, `labmux.model.alternative_escalation_problem`,
  `labmux.schema.carries_numbers`.
- One process per lab: a lock on the lab's state directory.

**Front ends**

- Eleven model-facing tools (`labmux.tools.Toolset`), the same for every lab.
- An MCP server over stdio (`labmux mcp`) and HTTP (`labmux serve --mcp`, with a client token);
  `build_server` and `http_app` accept the console's address as a function.
- The terminal chat (`labmux chat`), with approval prompts and an emergency stop on `!`. Model text
  is indented and, on a colour terminal, lightly formatted (bold, code, headings), never at the left
  margin where labmux's own lines are.
- The operator console in a browser (`labmux serve`): sign-in with an operator token, approvals,
  jobs, the emergency stop and its reset, and chats with a model. It is laid out as a chat: a
  header with the emergency stop and the SIMULATED or REAL HARDWARE banner, a sidebar of
  conversations and saved automations, the conversation with approval cards under the tool calls
  that wait for them, and a Lab panel (devices, activity, audit log); System, Light and Dark
  themes. A model's reply is rendered from a small, fixed part of Markdown (`static/markdown.js`)
  into elements the page builds itself; it never parses HTML, and everything else from a device,
  driver or model is plain text. Its two stop requests are carried out whatever their body;
  everything else must be JSON of at most 64 KiB (`labmux.web.security.is_stop_request`,
  `check_method(..., stop=...)`). `POST /api/estop/reset` reports the devices the reset connected
  (`devices`), and `GET /api/session` says what to do when the chat is unavailable
  (`chat.remedies`; `create_app(chat_unavailable_remedies=...)`).
- Model backends `anthropic` (Claude through the Messages API, default model `claude-opus-5-5`) and
  `scripted` (for tests and demonstrations).
- A command line for operators: `init`, `check`, `devices`, `describe`, `call`, `read`, `estop`,
  `audit`, `console`, `plugins`, and `new-driver` / `new-capability` for driver and capability
  authors. `labmux check` also checks the `agent` section without making the backend; `labmux check
  --connect` lists the drivers' `connect_effects` before it asks, and `labmux describe` shows them
  ("connecting: ..."); `labmux audit verify --anchors` checks a copied log against copied anchors.
  An unknown driver name with a dot (`labmux check --driver acme.thermo_bath` right after `labmux
  new-driver`) says to install the package or to name the driver by its file. `labmux estop
  engage` does not depend on a readable `lab.yaml`: when the file cannot be read it still reaches a
  running process that keeps its state in the default `.labmux` beside it, and whenever it cannot
  engage the stop it says "THE EMERGENCY STOP WAS NOT ENGAGED".
- The operator console behind a forwarding proxy: `server.public_url` in `lab.yaml` or
  `--public-url URL` on `labmux serve`, `labmux chat --console` and `labmux mcp --console` (the
  option wins). The address's host joins the console's allowed `Host` values and its origin the
  allowed origins; the sign-in link and `labmux console --print` use it; an https address makes
  the session cookie `Secure`; the page itself may be opened by a link in another site's page (the
  terminal of a Codespace), the API not. No proxy header (`X-Forwarded-*`, `Forwarded`) is trusted,
  and a warning at start names the address.
- GitHub Codespaces: `.devcontainer/` installs labmux with all extras, copies the demonstration
  bench (`examples/demo/lab.yaml`: the demo bench without its standing approval) to `demo/lab.yaml`,
  forwards port 8765 and starts the console under the Codespace's https address;
  `ANTHROPIC_API_KEY` comes from a Codespaces secret. Not tried in a real Codespace: a local
  reverse-proxy test stands in for GitHub's proxy, and there is no browser test through it.
- The Claude backend asks again in a plainer form when the API rejects the first request of a
  conversation with a 400 (first without the API's own retry on another model, automatic caching
  and notes as system messages; then without thinking and effort settings and cache markers), and
  stays in the form that was accepted.
- The demo bench (`labmux init`) comes with `agent.instructions` that make the model automate a
  described manual workflow in steps: inventory, plan in plain language, dry run, ask, run, report,
  offer to save.
- Saved automations: a protocol that ran can be kept under a name in `automations/<name>.yaml`
  next to `lab.yaml` (`labmux.automations.AutomationStore`; names are lower-case letters, digits,
  `-` and `_`). Nothing runs from a saved file by itself: its steps are handed back to the model
  in the chat, which submits them with `run_protocol`, so the dry run, every check and every
  approval apply. The eleven tools are unchanged. In the console: "Save" on every finished protocol
  job, a "Saved automations" panel with "Run again", "Modify" and "Delete", and chat messages that
  show saved steps folded away; API `GET/POST /api/automations` and `GET/DELETE
  /api/automations/{name}`, for the operator only. In the terminal chat: `/save NAME [JOB]
  [--replace]`, `/load NAME` (attaches the steps to the next message) and `/automations`. A saved
  file that was edited by hand is read with a strict loader: anchors and aliases, duplicate keys,
  deep nesting, more than 500 steps or 256 KiB are refused with a hint.
- `labmux.protocol.check_step_shapes()` checks that steps have the shape `run_protocol` takes,
  without a lab; a protocol job keeps the steps it ran (`Job.protocol_steps`).

**Extending**

- A plugin registry with six entry-point groups (`labmux.capabilities`, `labmux.drivers`,
  `labmux.transports`, `labmux.simulators`, `labmux.safety_rules`, `labmux.backends`); the
  built-in plugins resolve through the same code. A device's `driver` is the name the configuration
  used to find it (a registry name or a reference); the descriptor's `declared_driver` carries the
  class's own name where it differs.
- Helpers for plugin authors: `labmux.units.conversion_note` (an unknown parameter that is a known
  one in another unit gets a note on converting), `labmux.scaffold.capability_class(cap_id, *,
  base_dir=None)` (accepts `package.module:Class` and `./file.py:Class`), and the public names
  listed above. Every public attribute of `Device`, `connect_effects` included, is in
  `labmux.device.RESERVED_NAMES` and cannot be a command or property name.

**Packaging**

- Portability fixes for macOS and Windows, from the CI's runners there: the command line, the
  configuration loader (a Windows path in a driver reference), the lab lock, and the HTTP, serial
  and VISA transports where Windows or macOS behave differently from Linux, and tests that assumed
  Linux. The suite now passes on GitHub's macOS and Windows runners (see "Not done" above for what
  that does not show).
- Tests that needed a timer to fire within a few milliseconds, and so failed on Windows now and
  then, wait for what they check instead. `LABMUX_COARSE_TIMERS=0.05` runs the suite with every
  event-loop timer ending on a 50 ms tick, as Windows ends them on its 15.6 ms one; a CI job does so
  on every push to main and every pull request (see CONTRIBUTING.md).
- The declared minimum versions are the ones tested: a CI job installs the lowest versions they
  resolve to (`uv pip install --resolution lowest-direct`) on Python 3.11 and runs the suite.
  Floors raised to what that job showed to work: `jsonschema>=4.25`, `starlette>=0.41.2` (earlier
  releases import `multipart`, which warns; 0.41.1 is yanked), `uvicorn>=0.31.1`, `httpx2>=2.16.1`
  (earlier releases raise on a redirect to an invalid location even when redirects are not
  followed), `pyvisa>=1.15`, and for the tests `pyvisa-sim>=0.7.1` (0.6.0 fails five VISA tests,
  0.7.0 hangs; 0.7.1 needs pyvisa 1.15).

**Documentation and examples**

- A demonstration with its runbook: [docs/demo-runbook.md](docs/demo-runbook.md) walks through
  automating a manual dilution series from the console's chat - plan, dry run, approval card, run,
  results, save, reopen and change - on the bench `examples/demo/lab.yaml`, with a rehearsal that
  plays it through the real console in a browser with a scripted stand-in for the model
  (`examples/demo/rehearse.py`). The rehearsal passes; the chat through labmux's own Claude client
  and a real Codespace were not tried.
- A recorded walkthrough of that demonstration in which Claude answers:
  `docs/img/demo/walkthrough.mp4` (5 min 5 s, ten captioned steps) and `walkthrough.gif` in the
  README (the first five steps at three times the speed). Claude wrote each answer live from
  labmux's real system prompt, tools and tool results, handed to it through a file bridge made for
  the recording; labmux's own Claude client was not involved, and the bridge is not in this
  repository. The scientist's messages were typed by the person recording; the waiting is cut;
  every instrument is simulated. The page is untouched except for a pointer and a page zoom; the
  captions are added below the picture.
  [docs/demo-runbook.md](docs/demo-runbook.md#the-recorded-walkthrough) says what it shows and how
  it was made.
- `examples/demo/record.py` records the same scenario with the scripted stand-in for the model, no
  model and no key needed. It writes to a directory of its own (`--out`, by default beside its
  scratch directory), not over the published files.
- The demonstration in a web page ([docs/browser-demo.md](docs/browser-demo.md),
  [examples/browser/](examples/browser/README.md)): labmux's package, its operator console and the
  demo bench run in the browser under Pyodide 0.29.0, shipped with the page; there is no server.
  The chat asks Claude through labmux's own agent loop, so every call still goes through labmux's
  checks, approvals and limits, with a model backend of the page's own (Claude answers with one
  JSON object of words and tool calls; no native tool use). It is published by hand as a claude.ai
  artifact (<https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2>). A visitor who is not the page's
  owner gets it without Claude; in a copy of their own (claude.ai's "duplicate") the chat asks
  Claude on the visitor's own Claude account, and the page tells visitors how to make one. Without
  Claude the console runs without the chat. The CI job `browser-demo` downloads the runtime, builds
  the page and runs its tests in Chromium, with stand-ins for Claude. Tried: a fresh Claude carried
  the whole scenario through the page's protocol with all 18 replies in the right form (the wording
  of the page's instructions was changed afterwards and not run again); in an emulation of the
  claude.ai artifact viewer (not on claude.ai itself) the page started and asked no other address
  for anything, and the viewer offered Claude to the page for its owner and not for a visitor who
  may only view; a stand-in answered the chat there. Not tried: the duplicate itself; the page's
  chat answered by a real Claude inside the real claude.ai viewer (none is recorded).

- [SAFETY.md](SAFETY.md), the pages under [docs/](docs/index.md), and the
  [examples](examples/README.md): the demo bench, every simulated instrument, a mixed real and
  simulated bench, a Python script, a plugin package, and MCP client configuration.
