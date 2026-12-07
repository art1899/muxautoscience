# Examples

Everything here runs without hardware and without a model provider's account, except where a
section says it starts a chat. Run the commands from the repository's top directory, in the
environment where labmux is installed ([README](../README.md) says how), unless a section says
otherwise.

| example | what it shows |
|---|---|
| [`demo_lab.yaml`](demo_lab.yaml) | the demo bench that `labmux init` writes: eleven simulated instruments with a coherent safety policy |
| [`full_bench.yaml`](full_bench.yaml) | each of the 28 simulated instruments once |
| [`mixed_lab.yaml`](mixed_lab.yaml) | a configuration for a real bench: real drivers, shared transports, standing approvals, interlocks |
| [`scripting/`](scripting/README.md) | operating a lab from a Python script, with no model |
| [`plugin-package/`](plugin-package/README.md) | an installable package that adds one plugin to each of labmux's six plugin groups |
| [`mcp/`](mcp/README.md) | configuration for MCP clients, and a script that connects to labmux as an MCP client |
| [`demo/`](demo/lab.yaml) | the bench of the demonstration in [docs/demo-runbook.md](../docs/demo-runbook.md) (the demo bench without its standing approval), `rehearse.py`, which plays the demonstration through the real console with a scripted stand-in for the model, and `record.py`, which records it |
| [`browser/`](browser/README.md) | the demonstration as one web page: labmux under Pyodide in the browser, with its console, the demo bench and a chat with Claude |

## Where the examples keep their state

A lab keeps its audit log, its emergency-stop latch and its lock in a state directory: `.labmux/`
next to the configuration file unless the file names another with `state_dir:`. So running these
examples from a copy of the repository writes into `examples/`:

* `demo_lab.yaml` uses `examples/.labmux/`.
* `full_bench.yaml` sets `state_dir: .labmux-full-bench` and uses `examples/.labmux-full-bench/`,
  so that it can run next to the demo bench.
* `mixed_lab.yaml` sets `state_dir: lab-state` and uses `examples/lab-state/`.

Each example therefore has its own audit log, emergency-stop latch and lock. A second process on
the same example is refused with "this lab is already being operated by another labmux process".
For a lab of your own, start with `labmux init` in a directory of its own.
* With `--simulate`, the state goes into a `simulated/` directory inside the state directory.

## The demo bench: `demo_lab.yaml`

The same file that `labmux init` writes (`src/labmux/templates/demo_lab.yaml`): a liquid handler,
plate reader, heater-shaker, centrifuge, balance, thermocycler, plate sealer, hotplate stirrer, pH
meter, syringe pump and CO2 incubator, all simulated, with simulated time running 100 times faster
than real time. Its comments explain every section, including which requests run at once and which
wait for a person. The simulated instruments do not share samples: what the liquid handler pipettes
is not what the plate reader reads.

Check it:

```bash
labmux check -c examples/demo_lab.yaml
```

```text
examples/demo_lab.yaml: valid. Lab "Demo bench" - SIMULATED - no real hardware - 11 device(s).

sim.liquid_handler (device liquid_handler): ok
sim.plate_reader (device plate_reader): ok
...
sim.incubator (device incubator): ok

All checks passed.
```

Read a device, and run one command through the safety pipeline as the operator:

```bash
labmux read -c examples/demo_lab.yaml balance
```

```text
capacity_g = 220.0 g
readability_g = 0.0001 g
tare_weight_g = 0.0 g
weight_g = 0.0 g
weight_stable = true
```

```bash
labmux call -c examples/demo_lab.yaml heater_shaker set_temperature temperature_c=37
```

```text
job-197d3d3a succeeded
```

The job id differs on every run. `labmux chat -c examples/demo_lab.yaml` lets a model operate the
bench and needs credentials for Claude; `labmux serve -c examples/demo_lab.yaml` opens the operator
console. Both are described in [quickstart.md](../docs/quickstart.md).

## Every simulated instrument: `full_bench.yaml`

One device per `sim.*` driver, each with its defaults, for tests, for front-end work and for seeing
every kind of instrument labmux knows. It is not a bench anyone would build. The list of the
instruments and their capabilities is in [drivers/index.md](../docs/drivers/index.md#simulated-instruments).

```bash
labmux check -c examples/full_bench.yaml
```

```text
examples/full_bench.yaml: valid. Lab "Full simulated bench" - SIMULATED - no real hardware - 28 device(s).
...
All checks passed.
```

## A real bench: `mixed_lab.yaml`

What a configuration for real hardware looks like: a Mettler-Toledo balance, a NAMUR hotplate
stirrer, two New Era syringe pumps that share one pump line through a serial device server (a
transport defined once under `transports:`), a SCPI power supply on the network, and a simulated
plate reader and centrifuge. It shows a `state_dir`, an audit log written to disk record by record
(`fsync: true`), supervision of experimental drivers, standing approvals with an expiry date, a
deny rule, an interlock that refuses a pump stroke unless the stirrer turns, site limits, a raised
risk, and identity pinning.

Every real device in it carries `simulate: true`, so the file runs on any computer. The balance and
the pumps then talk to their drivers' own emulators; the stirrer and the power supply, whose drivers
have no emulator, become generic simulations of their capabilities, which is why `labmux check`
warns about them - and then replays the example exchanges in their files' `checks:` against the
drivers' own code. The shared pump line is not opened at all while both pumps are simulated, and
`labmux check` says so too:

```bash
labmux check -c examples/mixed_lab.yaml
```

```text
examples/mixed_lab.yaml: valid. Lab "Formulation bench, room 2.14" - SIMULATED - no real hardware - 7 device(s).
warning: shared transports not built, because no device that is not simulated uses them: 'pump_bus'

mettler.sics_balance (device balance): ok
namur.hotplate_stirrer (device stirrer): ok
  warning: namur.hotplate_stirrer: has no simulator() of its own, so the driver's own code was not exercised here - only what it declares was checked. (A lab can still simulate such a device with a generic twin of its capabilities, but that runs the twin's code, not this driver's.) Its 17 entries under 'checks:' are replayed against its own code by 'labmux check'; to cover more of it, add checks there.
  ok checks[0]: identify
  ok checks[1]: call set_temperature
  ...
All checks passed.
```

To use it for real, remove `simulate: true` from a device once the instrument is connected, set
its port or address, and work through the "Before you trust this driver" section of its page
([drivers/index.md](../docs/drivers/index.md)). The stirrer's and the power supply's YAML drivers
have theirs in [declarative-drivers.md](../docs/declarative-drivers.md#the-shipped-examples); check
every line marked `VERIFY` in the driver file against your instrument as well. Every key is explained in
[configuration.md](../docs/configuration.md).

## Scripting: `scripting/`

`warm_and_stir.py` warms a simulated hotplate stirrer, stirs, switches the heating off, and then
asks for a temperature that its standing approval does not cover - which is refused, because a
script has no person to ask. It runs in about five seconds:

```bash
cd examples/scripting && python warm_and_stir.py
```

```text
set_temperature 65 degC: succeeded
plate at 64.0 degC
start_stirring 400 rpm for 120 s: succeeded
stop_temperature_control: succeeded
set_temperature 90 degC: denied - approval_unavailable: stirrer_1.set_temperature needs human approval (risk: moderate), but no approval channel is attached
audit log: /path/to/examples/scripting/.labmux/audit.jsonl
```

[scripting/README.md](scripting/README.md) explains each call.

## A plugin package: `plugin-package/`

`acme-labmux` adds a capability, its simulator, a driver with an emulator, a safety rule, a
transport and a model backend, for a made-up UV chamber, and registers them through entry points.
Installing it into the environment is what makes labmux see them; its tests use the conformance
checks of `labmux.testing`. Steps to install, check, test and uninstall it:
[plugin-package/README.md](plugin-package/README.md). The walkthrough is
[extending.md](../docs/extending.md).

## MCP clients: `mcp/`

`claude-desktop.json`, `claude-code-stdio.mcp.json` and `claude-code-http.mcp.json` are
configuration snippets for Claude Desktop and Claude Code; replace the `/path/to/` parts with your
own. `check_client.py` connects to labmux the way an MCP client does and prints what a client is
offered, without a model and without changing anything in the lab (it needs
`pip install -e '.[mcp]'` in the repository's top directory):

```bash
cd examples/mcp && python check_client.py stdio ../full_bench.yaml
```

```text
server: labmux 0.1.0
protocol: 2026-07-28
instructions: 6586 characters, beginning: You operate laboratory equipment in 'Full simulated bench' t...
tools (11):
  list_devices     read-only, idempotent
  ...
  emergency_stop   destructive, idempotent
lab: Full simulated bench; emergency stop engaged: False; devices: 28
```

How to set up each client, and what a client can and cannot approve: [mcp.md](../docs/mcp.md) and
[mcp/README.md](mcp/README.md).

## In a web page: `browser/`

A static page that runs labmux's own Python code in the browser (Pyodide 0.29.0, shipped with the
page), with the operator console, the simulated demo bench (`examples/demo/lab.yaml`) and a chat
that asks Claude to work through labmux's agent loop. It is built in two forms: a claude.ai
artifact, where the chat runs on the viewer's own Claude account, and a website for GitHub Pages,
where the visitor enters their own Anthropic API key. Building it needs the Pyodide files it
downloads and, for the website, Node 22 and npm:

```bash
python examples/browser/tools/fetch_runtime.py
```

```bash
python examples/browser/build.py --target artifact
```

It writes the page to `examples/browser/site/` (about 34 MB, ignored by git) and lists each file with
its size; `--target web` writes the website to `examples/browser/site-web/`.

Its tests (Playwright with Chromium; about eight minutes) are not part of `python -m pytest tests`:

```bash
python -m pytest examples/browser/tests -q
```

Where to try it, what is sent where and what has been tried: [docs/browser-demo.md](../docs/browser-demo.md).
The page's own description, file by file: [browser/README.md](browser/README.md).
