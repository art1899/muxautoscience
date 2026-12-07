# labmux

labmux puts laboratory instruments behind one standard interface that people and AI models such as
Claude can use. A model sees every instrument through the same eleven tools; every request it makes
goes through one safety pipeline that checks it, asks a person where the lab's policy says so, and
records it. labmux is open source (Apache-2.0), written in Python, and works with simulated
instruments out of the box.

**Status: version 0.1.0, alpha** (`SPEC_VERSION` 1; interfaces may still change). The tests run
against simulators, emulators and fakes; no driver in this repository has been run against its
instrument, and the chat backend has never been run against the live Anthropic API. Every
real-hardware driver is marked `experimental`, and by default labmux asks a person before each
action through one on a real instrument. Not for clinical or
diagnostic use. Read [SAFETY.md](SAFETY.md) before you connect anything that can hurt someone.
What 0.1 leaves out: [docs/roadmap.md](docs/roadmap.md); changes: [CHANGELOG.md](CHANGELOG.md).

## Try it in your browser

Nothing to install: the simulated demonstration bench, labmux and its operator console run inside one
web page (labmux's own Python code, under Pyodide), and the console's chat asks Claude to plan and run
the work through labmux's checks and your approvals. Every instrument is simulated; a reload starts a
fresh bench.

* **On claude.ai:** <https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2> (public). The chat runs on your
  own Claude account; the claude.ai viewer is expected to ask you once whether the page may use it. The
  copy published there is put up by hand from a build of this repository and can lag behind it.
* **As a website, with your own Anthropic API key:** the same page is built by the GitHub Pages workflow
  (`.github/workflows/pages.yml`) and will be served at `https://art1899.github.io/muxautoscience/` once
  GitHub Pages is enabled for this repository, which it is not yet. The key stays in your browser and is
  sent only to api.anthropic.com.

Not yet tried: Claude answering the page's chat on either way (the page's tests use stand-ins for
Claude), and the API-key way with a real key.
[docs/browser-demo.md](docs/browser-demo.md) says what is sent where, what is simulated, how to build
and test the page, and what has and has not been tried with a real Claude.

## Open in GitHub Codespaces

Nothing to install on your computer: the repository opens in your browser with labmux installed and
a simulated demonstration bench running. Not yet tried in a real Codespace: the steps follow
`.devcontainer/`, which was tested locally behind a stand-in for GitHub's proxy.

1. Optional, for the chat with Claude: add your Anthropic API key as a Codespaces secret named
   `ANTHROPIC_API_KEY` (GitHub, Settings, Codespaces, Secrets; give this repository access to it).
   Without it everything else works and the chat says it is unavailable.
2. Open <https://codespaces.new/art1899/muxautoscience> and create the Codespace.
3. While it is created, `.devcontainer/post-create.sh` installs labmux with all its extras and
   copies the demonstration bench (`examples/demo/lab.yaml`) to `demo/lab.yaml`. When the terminal
   opens, `.devcontainer/start-demo.sh` starts the operator console on port 8765 and prints a
   sign-in link under the Codespace's own https address
   (`https://<codespace>-8765.app.github.dev/#token=...`).
4. Open that link: it signs you in. Run `bash .devcontainer/start-demo.sh` again to see the link
   of the running console.

Everything on that bench is simulated - pipettes, plate reader, centrifuge, balance - and its time
runs 100 times faster; nothing touches real hardware. The forwarded port stays private (only you,
signed in to GitHub, can open it); the console accepts exactly that one address through
`--public-url`, and whoever has the address and the sign-in link operates the lab. The lab's state
and your saved automations are kept in `demo/`, which git ignores.

On your own computer, after the installation below:
`labmux serve -c examples/demo/lab.yaml --open` (the console at `http://127.0.0.1:8765`).

[docs/demo-runbook.md](docs/demo-runbook.md) walks through a demonstration on that bench, sentence
by sentence: describe a manual workflow in the chat, read the plan, approve it, see the results, save
the automation under a name, reopen it and ask for a change.

![The demonstration in the operator console with Claude answering: the request in the chat, the plan and its dry run, the approval card, the plate carried over by hand, the readings and the save under a name](docs/img/demo/walkthrough.gif)

This is a recording of that demonstration on the simulated bench. Claude wrote the model's answers
live, from labmux's own instructions, tools and tool results, but through a bridge made for the
recording, not through labmux's own client for the Claude API, which has still not been run against
the live API. The time Claude took to answer is cut out. The GIF shows the first five of the ten
steps (the request, the plan and its dry run, the approval, the reading, the save) at three times
the speed; [the video](docs/img/demo/walkthrough.mp4) (5 min 5 s, captioned, no sound) goes on to
reopen the saved automation and change it.
[docs/demo-runbook.md](docs/demo-runbook.md#the-recorded-walkthrough) says how it was made and what
is real.

## Sixty seconds, no hardware

You need Python 3.11 or newer. labmux has no package index release yet: install it from a copy of
this repository; run these in its directory. `[all]` adds the chat, the MCP server, the browser
console and the serial and HTTP transports.

```bash
python3 -m venv .venv && . .venv/bin/activate
```

```bash
pip install '.[all]'
```

Write a demo bench of eleven simulated instruments into a new directory, go there and check it:

```bash
labmux init my-lab && cd my-lab
```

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

Then let a model operate it. The terminal chat needs access to Claude: sign in with
`ant auth login` (a browser sign-in to the Claude Console), or set `ANTHROPIC_API_KEY`. labmux never
asks for, stores or prints a key.

```bash
labmux chat
```

Or open the operator console in a browser (approvals, stop, a chat of its own):

```bash
labmux serve --open
```

Type `!` and Enter in the chat to stop everything. The [quickstart](docs/quickstart.md) covers the
terminal, the browser, Claude Code and Claude Desktop.

## How it fits together

```text
 terminal chat     operator console    MCP clients               CLI, Python scripts
 (labmux chat)     (labmux serve)      (labmux mcp, serve --mcp) (labmux call, labmux.Lab)
       \                 |                 /                          |
        Toolset: the same eleven tools for every lab                  |
                         |                                            |
 Lab: validate -> risk -> safety rules -> approval by a person -> one action per device
      at a time -> job -> audit log; the emergency stop      <--------+
                         |
 drivers: Device classes built from capabilities (temperature_control, weighing, ...)
                         |
 transports: serial, tcp, visa, http    (or a simulator / an emulator)
                         |
                   the instrument
```

A model gets no tool per instrument but `list_devices`, `describe_device`, `read_properties`,
`execute_command`, `run_protocol`, `get_job`, `cancel_job`, `get_lab_status`, `wait`, `stop_device`
and `emergency_stop`, and looks the instruments up as data ([docs/concepts.md](docs/concepts.md)).

## The standard in one example

A *capability* is a set of commands and properties that means the same on every instrument that
offers it. `labmux spec temperature_control` prints one (after the one it extends):

```text
...
temperature_control (Temperature Control): Hold a block, plate nest, vessel, bath or chamber at a temperature.
  extends: temperature_sensing
  command set_temperature [required, risk low]
      Set the target temperature and start regulating towards it.
      param temperature_c: number, degC, -273.15 to 3000
      param ramp_rate_c_min: number, degC/min, > 0 to 6000, may be null (optional)
  command stop_temperature_control [required, risk low, stop]
  ...
```

Two very different instruments implement it: a hotplate stirrer that speaks the NAMUR line protocol
over RS-232, and an Opentrons Temperature Module that is reached through its robot's HTTP API. Both
are in one lab file; `simulate: true` lets it run without the hardware:

```yaml
# lab.yaml
labmux: 1
lab:
  name: Two ways to hold 37 degC
devices:
  stirrer:
    driver: namur.hotplate_stirrer         # a line protocol over RS-232
    transport: {type: serial, port: /dev/ttyUSB0}
    simulate: true
  temp_module:
    driver: opentrons.temperature_module   # JSON over HTTP, through the robot
    transport: {type: http, base_url: "http://192.168.50.10:31950"}
    simulate: true
```

The request is the same for both:

```bash
labmux call stirrer set_temperature temperature_c=37
```

```bash
labmux call temp_module set_temperature temperature_c=37
```

Each prints the job and its outcome:

```text
job-3279fac9 succeeded
```

In simulation both run at once. On the real instruments labmux asks a person first, even at low
risk, because both drivers are `experimental` (see [the safety model](#the-safety-model)).

On the wire the NAMUR driver sends `OUT_SP_1 37.0`, `START_1`, the setpoint again and `IN_SP_1` to
read it back; the Opentrons driver sends `POST /commands` with `temperatureModule/setTargetTemperature`.
Each narrows the capability to its instrument (`limits`: 0 to 310 and 4 to 95 degC). In this
simulated run the Opentrons driver talks to an emulator of the robot's API; the NAMUR driver has
none, so a generic simulation of its capabilities stands in for it. `labmux devices` says which:
`[simulated by a generic twin, experimental driver]` for the stirrer, `[simulated by its emulator,
experimental driver]` for the module.

## Adding a real instrument

Add a device to `lab.yaml` with the instrument's driver and how it is connected. A Mettler-Toledo
balance on a USB serial adapter:

```yaml
devices:
  balance_1:
    driver: mettler.sics_balance
    name: Analytical balance, bench 3
    notes: Beside the fume hood. Tare with the empty vessel on the pan.
    transport: {type: serial, port: /dev/ttyUSB0}
    identity:
      serial: "B207696838"     # refuse any other balance on this port
```

`labmux check --connect` then opens the port, asks the balance to identify itself and reads its
properties once. It sends no command; what connecting does on top of that is up to the driver and
is shown before you confirm (this balance driver only queries, and its first query ends a weight
stream that other software may have left running). The
[quickstart](docs/quickstart.md#your-first-real-instrument) goes through it. Drivers: [docs/drivers/index.md](docs/drivers/index.md). No driver for yours:
[docs/writing-drivers.md](docs/writing-drivers.md) (an instrument with a line-based protocol may
need only a YAML file, [docs/declarative-drivers.md](docs/declarative-drivers.md)). Every key: [docs/configuration.md](docs/configuration.md).

## The safety model

What it cannot do comes first:

* **labmux is software and cannot see the bench.** Its emergency stop tells each driver to bring
  its instrument to a safe state; it cuts no power and does not replace an instrument's hardware
  emergency stop. It does not know what is on a deck, in a tube or near a rotor, and a person who
  approves a request is trusted to have looked.
* **Nothing here has met real hardware.** Every real-instrument driver and bridge is
  `experimental`: it was written from documentation and tested against emulators and stand-ins.
  By default (`supervise_experimental: true`) a person approves every action through such a
  driver on a real instrument; a simulated device is not supervised for this reason.
* **One pipeline for every request.** A model, the console, the command line and a Python script
  all reach an instrument through `Lab.submit`: parameters are checked against the command's schema
  and the site's `limits`, the risk is worked out (`safe`, `low`, `moderate`, `high`), the safety
  rules run (emergency stop, deny list, rate limits, interlocks), a person is asked where the
  policy says so, and each step is written to a hash-chained audit log (`labmux audit verify`).
* **Only people approve.** Requests at `confirm_at` (default `moderate`) and above wait for a
  person at a terminal (`labmux chat`, `labmux call`) or in the operator console. A dialog shown
  by an MCP client may approve up to `moderate` (`client_approval_max_risk`), because labmux
  cannot tell whether a person answered it. No tool argument means "approved", and nothing in
  labmux approves its own requests.
* **Stopping is never held back.** Stop commands, `stop_device` and `emergency_stop` need no
  approval and run during an emergency stop, also on a device in its error state; whether the
  instrument stops is up to its driver. The emergency stop cancels every job, stops every device,
  and is saved to disk: the next start comes up stopped and connects no instrument (connecting can
  make one move), so nothing can be read until a person resets the stop (`labmux estop reset
  --note ...` at a terminal, or the console). The reset connects them.

[SAFETY.md](SAFETY.md) states what each of these means, what is not implemented, and what the site
must do itself. [docs/deployment.md](docs/deployment.md) covers running it next to real equipment.

## What is in the box

* **32 capabilities**: liquid handling, plate reading (absorbance, fluorescence, luminescence),
  temperature, shaking, stirring, centrifugation, weighing, thermocycling, pumps, valves, gases,
  pressure, power supplies, imaging, plate sealing and peeling, labware transport and more, each
  with a simulator ([docs/capabilities.md](docs/capabilities.md); `labmux plugins` lists them).
* **28 simulated instruments** (`sim.*` drivers), from a balance to an HPLC; `examples/full_bench.yaml`
  has each of them once.
* **Drivers and bridges for real instruments**, all `experimental` (written from documentation,
  never run against the instrument):

  | driver | for | needs |
  |---|---|---|
  | `mettler.sics_balance` | Mettler-Toledo balances (MT-SICS levels 0 and 1) | `labmux[serial]` |
  | `newera.ne1000` | New Era NE-1000 syringe pumps | `labmux[serial]` |
  | `namur.hotplate_stirrer` | hotplate stirrers with the NAMUR command set (YAML driver) | `labmux[serial]` |
  | `scpi.power_supply` | SCPI DC power supplies, one output (YAML driver) | tcp: nothing; `labmux[visa]` or `labmux[serial]` |
  | `opentrons.robot`, `opentrons.temperature_module`, `opentrons.heater_shaker` | Opentrons OT-2 and Flex over HTTP | `labmux[http]` |
  | `sila2.device` | SiLA 2 servers (bridge; run only against test servers built with `unitelabs-sila`) | `labmux[sila]` |
  | `pylabrobot.liquid_handler` | liquid handlers through PyLabRobot 0.2 (bridge) | `labmux[pylabrobot]` |

* **Front ends**: the terminal chat (`labmux chat`), the operator console in a browser
  (`labmux serve`), an MCP server over stdio (`labmux mcp`) or HTTP (`labmux serve --mcp`), and a
  command line for operators (`labmux call`, `labmux read`, `labmux estop`, `labmux audit`).
* **Model backends**: Claude through the Anthropic Messages API (default model `claude-opus-5-5`;
  tested only against a fake of the SDK's wire format), and a scripted backend for tests and demos.

## Extending labmux

Capabilities, drivers, transports, simulators, safety rules and model backends are plugins found
through Python entry points (`labmux.<group>`); `labmux plugins` shows what is installed. See
[docs/extending.md](docs/extending.md); `labmux new-driver` and `labmux new-capability` write the
starting files. The standard, for another implementation: [docs/specification.md](docs/specification.md).
All pages: [docs/index.md](docs/index.md); first questions: [docs/faq.md](docs/faq.md).
Contributing: [CONTRIBUTING.md](CONTRIBUTING.md); security and safety defects: [SECURITY.md](SECURITY.md).

## Licence

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).
