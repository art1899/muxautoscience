# Quickstart

This page takes you from nothing to a simulated bench operated by a model in three ways - the
terminal chat, the operator console in a browser, and an MCP client (Claude Code or Claude
Desktop) - and then to your first real instrument. Everything up to the last section runs without
hardware. Commands are for macOS and Linux; on Windows see the [FAQ](faq.md#does-it-run-on-windows).

## Install

You need Python 3.11 or newer. labmux has no release on a package index yet, so install it from a
copy of this repository. In the repository's directory:

```bash
python3 -m venv .venv && . .venv/bin/activate
```

```bash
pip install '.[all]'
```

`[all]` adds the terminal chat (`anthropic`), the MCP server (`mcp`), the console (`starlette`,
`uvicorn`) and the serial and HTTP transports. Check that the command is there:

```bash
labmux --version
```

```text
labmux 0.1.0
```

## The demo bench

Make a directory for your lab and write the demo configuration into it:

```bash
labmux init my-lab && cd my-lab
```

```text
Wrote my-lab/lab.yaml: a bench of simulated instruments; nothing touches real hardware.

Next:
  labmux check -c my-lab/lab.yaml    # validate it and run the drivers' checks
  labmux chat -c my-lab/lab.yaml     # talk to the lab (needs a model; see 'labmux chat --help')
  labmux serve -c my-lab/lab.yaml    # the operator console in your browser
```

Every command reads `./lab.yaml` unless `-c PATH` or the environment variable `LABMUX_CONFIG`
names another file; after `cd my-lab` the commands below need neither.

`lab.yaml` describes eleven simulated instruments: a liquid handler, a plate reader, a
heater-shaker, a centrifuge, a balance, a thermocycler, a plate sealer, a hotplate stirrer, a pH
meter, a syringe pump and a CO2 incubator. It is commented line by line; read it once. Three things
in it matter for what follows:

* `confirm_at: moderate` - requests of moderate or high risk wait for a person's approval.
* One standing approval: `transfer` on the liquid handler, up to 300 uL, runs without asking, so
  that a dilution series does not ask about every transfer.
* `time_scale: 100` - simulated time runs a hundred times faster than real time.

The simulated instruments do not share samples: what the liquid handler pipettes is not what the
plate reader reads, and the balance reads 0 g because nothing is put on its pan.

Check the file. This validates it and runs each driver's conformance checks on its simulation:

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

You can operate the bench yourself before any model is involved. `labmux describe heater_shaker`
shows every command with its parameters, units, limits and risk. `labmux call` runs one command
through the full safety pipeline, as you, the operator:

```bash
labmux call heater_shaker set_temperature temperature_c=37
```

```text
job-e4be6e77 succeeded
```

A setpoint above the site limit in `lab.yaml` (70 degC on this heater-shaker) is refused before
anything is sent:

```bash
labmux call heater_shaker set_temperature temperature_c=99
```

```text
error: invalid parameters for heater_shaker.set_temperature: temperature_c = 99 is above the maximum of 70 degC
hint: 'labmux describe heater_shaker' lists the parameters of set_temperature with their units and ranges.
```

Above 60 degC the command is of moderate risk, and labmux asks on the terminal. Only the word
`yes` approves; `y` or anything else refuses:

```bash
labmux call heater_shaker set_temperature temperature_c=65
```

```text
+==============================================================================
| APPROVAL NEEDED - labmux asks you, the operator. Nothing the model writes can answer this.
|
| root (via terminal) asks to run on SIMULATED devices only:
|   heater_shaker.set_temperature(temperature_c=65.0 degC)  risk: MODERATE [SIMULATED]
|     what:   Set the target temperature and start regulating towards it.
|     why:    moderate risk; hot enough to burn skin (above 60 degC); the plate adapter can scald
|     above 60 degC
|     limits: temperature_c 30 to 70 degC
| Request apr-5691c1d2, digest 693ca0d2. Unanswered requests are refused.
|
| To approve, type: yes
| Anything else refuses; "no <reason>" refuses with a reason; Ctrl-C refuses.
+==============================================================================
approve? yes
apr-5691c1d2 approved by root.
job-cd69437c succeeded
```

(That is a terminal 100 columns wide; the frame's lines wrap to fit yours.)

An answer typed within one second of the frame appearing is not taken. Ctrl-C at the prompt
withdraws the request ("Interrupted: job-... was withdrawn before it ran. Nothing was sent.", exit
status 130). When the output goes to a file or a pipe, the frame is written to the terminal's
stderr instead, so that it is still seen.

Without a terminal (input from a pipe or a script) there is nobody to ask, and the request is
refused with `needs human approval ... but no approval channel is attached` and
`Nothing was sent to the instrument.` Each `labmux call` starts the lab, runs one command and
closes it again, so a simulated instrument starts from scratch the next time.

## Way one: the terminal chat

The chat uses Claude through the Anthropic API by default. Sign in once with `ant auth login`
(a browser sign-in to the Claude Console), or set `ANTHROPIC_API_KEY` in your shell. labmux never
asks for, stores or prints a key; without one, the chat's first reply says how to sign in:

```text
!! No credentials for the Claude API were found. Run `ant auth login` (browser sign-in to the Claude Console), or set ANTHROPIC_API_KEY.
```

Start it in the directory that holds `lab.yaml`:

```bash
labmux chat
```

Type a request, for example "warm the heater-shaker to 65 degC". The exchange below is
illustrative: the lines at the left margin are what labmux prints (recorded from a real session in
which a scripted stand-in played the model under the default model's name), while
the model's tool call and the indented reply are an example - Claude chooses its own steps and
words.

```text
╭──────────────────────────────────────────────────────────────────────────────╮
│ labmux chat - lab "Demo bench" - SIMULATED - no real hardware                │
│ 11 device(s); model: claude-opus-5-5                                         │
╰──────────────────────────────────────────────────────────────────────────────╯
Type ! and Enter to stop everything (software stop; it does not replace the hardware emergency stop).

! stops everything · /help lists the commands · the left margin is labmux
> Warm the heater-shaker to 65 degC.

● execute_command(heater_shaker.set_temperature temperature_c=65)

╭──────────────────────────────────────────────────────────────────────────────╮
│ APPROVAL NEEDED - labmux asks you, the operator. Nothing the model writes    │
│     can answer this.                                                         │
├──────────────────────────────────────────────────────────────────────────────┤
│ model:claude-opus-5-5 (via chat) asks to run on SIMULATED devices only:      │
│   heater_shaker.set_temperature(temperature_c=65.0 degC)  risk: MODERATE     │
│       [SIMULATED]                                                            │
│     what:   Set the target temperature and start regulating towards it.      │
│     why:    moderate risk; hot enough to burn skin (above 60 degC); the      │
│         plate adapter can scald above 60 degC                                │
│     limits: temperature_c 30 to 70 degC                                      │
│ Request apr-846980d0, digest e53a9db0. Unanswered requests are refused.      │
├──────────────────────────────────────────────────────────────────────────────┤
│ To approve, type: yes                                                        │
│ Anything else refuses; "no <reason>" refuses with a reason; Ctrl-C refuses.  │
╰──────────────────────────────────────────────────────────────────────────────╯
approve? yes
apr-846980d0 approved by pat.

● execute_command(heater_shaker.set_temperature temperature_c=65)
  ⎿ job-0993bcb3 succeeded

  The heater-shaker is now holding 65 degC.

> /quit
```

What to know while you chat:

* `!` and Enter stops everything at once: every job is cancelled and every device stopped, and the
  lab stays stopped until you reset it with `/reset` (it asks why it is safe, then for the word
  `reset`).
* Lines from the model are indented; lines at the left margin come from labmux. An approval box is
  always labmux's own. A tool call is a line with a bullet (`●`), its outcome the indented line
  below it behind `⎿` (`*` and `->` on a terminal without these characters; see
  [chat.md](chat.md#reading-the-screen)).
* Ctrl-C interrupts the model's turn - jobs that are already running keep running - and refuses an
  open approval. `/help` lists the other commands (`/status`, `/jobs`, `/stop DEVICE`, ...).
* `labmux chat -p "What is on the bench?"` runs one request and exits.

Things to try on the demo bench (from the comments in `lab.yaml`): "make a two-fold dilution series
in row A and read it at 450 nm", "spin the tubes for five minutes at 2000 x g, then weigh them",
"set up a PCR plate and run 30 cycles", "stir the beaker, calibrate the pH meter and measure the pH".
Every slash command, the model options and what a turn may do are in [chat.md](chat.md).

## Way two: the operator console in a browser

```bash
labmux serve --open
```

```text
labmux serve - lab "Demo bench" - SIMULATED - no real hardware - 11 device(s)
Operator console: http://127.0.0.1:8765/#token=...
  This link signs you in; it is shown only here. 'labmux console' opens it again.
Press Ctrl-C to stop serving.
```

`--open` opens the link in your browser (where none can be opened, it says "No browser could be
opened here: open the sign-in link above (or below) yourself."); without it, copy the link. On a
computer with several accounts, prefer copying it: `--open` hands the link to the system's browser
launcher, whose command line other accounts can see. The link carries a sign-in
token, so do not paste it anywhere else. The console listens on this computer only
(127.0.0.1, port 8765 unless `--port` or the `server:` section says otherwise). It shows the
devices, the jobs, the requests waiting for approval, a stop button for each device and for the
whole lab, and a chat with the same model as `labmux chat` (the same credentials apply;
`--no-chat` leaves it out). A request the browser chat makes is approved on an approval card that
appears in the conversation, under the tool call that waits for it; a message in the chat approves
nothing. Ctrl-C in the terminal stops serving; if jobs are still active it
lists them and asks whether to stop all devices.

One process operates a lab at a time. While `labmux serve` runs, `labmux call` and a second
`labmux chat` on the same `lab.yaml` are refused with a message that names the running process;
`labmux console` opens its console and `labmux estop` reaches it. To have the terminal chat and the
console together, run `labmux chat --console`. The console page is described region by region in
[operator-console.md](operator-console.md).

## Way three: an MCP client

MCP (the Model Context Protocol) lets an AI application such as Claude Code or Claude Desktop use
tools that another program offers. `labmux mcp` offers the lab's eleven tools to one client over
stdin and stdout; the client starts it and talks to it. The model is then the client's, not
labmux's: labmux needs no credentials for this.

The client starts labmux from a directory of its own choosing, so give full paths: the `labmux`
program inside your virtual environment (`command -v labmux` prints it while the environment is
active) and your `lab.yaml`. Below, replace `/path/to/` with yours.

**Claude Code.** Add the server with the `claude mcp add` command; everything after `--` is the
command Claude Code runs:

```bash
claude mcp add labmux -- /path/to/.venv/bin/labmux mcp -c /path/to/my-lab/lab.yaml --console
```

**Claude Desktop.** Claude Desktop reads local MCP servers from its file
`claude_desktop_config.json`. The entry is
[`examples/mcp/claude-desktop.json`](../examples/mcp/claude-desktop.json), in the form that Claude
Code's MCP documentation shows for that file ([mcp.md](mcp.md#claude-desktop) names the source); it
was not tried in Claude Desktop:

```json
{
  "mcpServers": {
    "labmux": {
      "type": "stdio",
      "command": "/path/to/.venv/bin/labmux",
      "args": ["mcp", "-c", "/path/to/my-lab/lab.yaml", "--console"]
    }
  }
}
```

Claude Desktop's "custom connectors" are a different mechanism: according to Anthropic's support
article that [mcp.md](mcp.md#claude-desktop) links, Claude connects to them from Anthropic's cloud,
so they cannot reach a labmux on your computer.

**Approvals.** `--console` makes the same process host the operator console. Requests that need a
person are asked there, and only while a console page is open: with no console open, such a request
is refused at once (`approval_unavailable`) instead of waiting. labmux writes the console's
sign-in link to its stderr, which belongs to the client, so open the console from a terminal:

```bash
labmux console -c /path/to/my-lab/lab.yaml
```

A client that can ask its user on labmux's behalf (MCP *elicitation*) may also answer approvals of
up to moderate risk (`client_approval_max_risk`); anything above that is approved only through
labmux's own channels, the console and the terminal. How this works per client and protocol
version is in [mcp.md](mcp.md).

**Over HTTP instead.** `labmux serve --mcp` serves the console and an MCP endpoint at
`http://127.0.0.1:8765/mcp` from one long-running process, for clients that connect to a URL. It
needs the client token that it writes to `.labmux/mcp-client-token` next to `lab.yaml`. For Claude
Code, in the lab's directory while `labmux serve --mcp` runs:

```bash
claude mcp add --transport http labmux http://127.0.0.1:8765/mcp --header "Authorization: Bearer $(cat .labmux/mcp-client-token)"
```

The two tokens - the console's sign-in token and the MCP client token - and who should get which
are explained in [mcp.md](mcp.md) and [deployment.md](deployment.md).

## After an emergency stop

An emergency stop - `!` in the chat, the console's button, the model's `emergency_stop` tool, or
`labmux estop engage REASON` - stays engaged, also across restarts, until a person resets it.
While the lab that was stopped keeps running, reading its devices still works and stop commands
still run; nothing else does. With no labmux process running, `labmux estop engage` only sets the
latch for the next start:

```bash
labmux estop engage "testing the stop"
```

```text
The emergency stop is engaged and saved: no labmux process operates this lab, so no device was told anything, and the next start of the lab comes up stopped.
```

```bash
labmux estop status
```

```text
ENGAGED since 2026-12-07 01:47:15 by root: testing the stop
No labmux process operates this lab right now.
```

A lab that starts while the stop is engaged connects no instrument, because connecting initialises
an instrument and can make it move. Until the stop is reset, nothing can be read from the devices
either:

```bash
labmux read heater_shaker
```

```text
THE EMERGENCY STOP IS ENGAGED (testing the stop): nothing that acts will run until an operator resets it ('labmux estop reset --note ...', or the console).
not connected while the emergency stop is engaged: liquid_handler, plate_reader, heater_shaker, centrifuge, balance, thermocycler, plate_sealer, hotplate, ph_meter, titrant_pump, incubator - nothing was initialised; resetting the emergency stop connects them ('labmux estop reset --note ...', or the console).
error: device 'heater_shaker' is not connected: the emergency stop is engaged
hint: The lab started while the emergency stop was engaged, so labmux has not connected it: connecting initialises an instrument, and that can make it move. Nothing can be read from it or sent to it until an operator resets the emergency stop, which connects it; asking again before that does not help. Tell the user.
```

Reset it at a terminal (it asks for the word `reset`), in the console, or with `/reset` in the
chat. The reset connects the instruments that were held back - so look at the bench first:

```bash
labmux estop reset --note 'nothing was running; test of the stop'
```

```text
Engaged by root: testing the stop
Resetting connects the instruments that were not connected while the stop was engaged (at the next start of the lab) - connecting initialises an instrument, and for some that makes it move:
  balance - its driver declares no effect of connecting (it may still initialise the instrument)
  centrifuge - its driver declares no effect of connecting (it may still initialise the instrument)
  heater_shaker - its driver declares no effect of connecting (it may still initialise the instrument)
  hotplate - its driver declares no effect of connecting (it may still initialise the instrument)
  incubator - its driver declares no effect of connecting (it may still initialise the instrument)
  liquid_handler - its driver declares no effect of connecting (it may still initialise the instrument)
  ph_meter - its driver declares no effect of connecting (it may still initialise the instrument)
  plate_reader - its driver declares no effect of connecting (it may still initialise the instrument)
  plate_sealer - its driver declares no effect of connecting (it may still initialise the instrument)
  thermocycler - its driver declares no effect of connecting (it may still initialise the instrument)
  titrant_pump - its driver declares no effect of connecting (it may still initialise the instrument)
Reset the emergency stop as root? Type 'reset' to confirm: reset
The emergency stop is released, recorded in the audit log as reset by root.
```

Before it asks, it lists each device with what its driver declares connecting does
(`connect_effects`); the demo's simulations declare nothing. With no labmux process running, as
here, the devices are connected at the next start. When a process operates the lab, the reset goes
through it: the question lists the devices that process holds back, and the reset connects them at
once and lists them (`connected: ...`, or `could not be connected: ... - fix it, then restart
labmux, which connects it ...`).

## Your first real instrument

This example uses a Mettler-Toledo balance with an RS-232 or USB connection (driver
`mettler.sics_balance`); the steps are the same for any driver in
[drivers/index.md](drivers/index.md). Read the driver's page first
([drivers/mettler-sics.md](drivers/mettler-sics.md) here): it says what the driver does, what was
never verified, and what to check with the instrument in front of you. The driver has not been run
against a balance; neither has any other driver in this repository.

**Find the port.** Plug the balance in and list the serial ports (this tool comes with pyserial,
which `[all]` installs):

```bash
python -m serial.tools.list_ports
```

On Linux a USB adapter appears as `/dev/ttyUSB0` or `/dev/ttyACM0`; the names under
`/dev/serial/by-id/` stay the same when you replug it. Set the balance's interface to the
settings its driver page gives (9600 baud, 8 data bits, no parity, 1 stop bit, no handshake).

**Describe it.** Add a device to `lab.yaml`, or start a new file:

```yaml
# lab.yaml
labmux: 1
lab:
  name: Bench 3
devices:
  balance_1:
    driver: mettler.sics_balance
    name: Analytical balance, bench 3
    notes: Beside the fume hood. Tare with the empty vessel on the pan.
    transport: {type: serial, port: /dev/ttyUSB0}
    simulate: true
```

With `simulate: true` the real driver talks to an emulator of the balance, so you can try
everything before the cable is in:

```bash
labmux check --connect
```

```text
lab.yaml: valid. Lab "Bench 3" - SIMULATED - no real hardware - 1 device(s).

mettler.sics_balance (device balance_1): ok

balance_1 [simulated, mettler.sics_balance]: idle
  identity: {"serial": "0123456789", "model": "LABMUX-EMU", "firmware": "1.00 0.0.0.0.0"}
  capacity_g = 220.0 g
  tare_weight_g = 0.0 g
  weight_g = 0.0 g
  weight_stable = true

All checks passed.
```

**Connect it.** Delete the line `simulate: true`. `labmux check --connect` now opens the port,
asks the balance to identify itself and reads its properties once. It sends no command, but
connecting runs the driver's connect sequence, which for some instruments acts (a robot
initialises and moves, a pump gets settings written). For real instruments it wants your
confirmation (`--yes`, or an answer at the terminal) and first says what each driver declares
that connecting does; for this balance:

```text
error: --connect would connect to 1 real instrument(s) (balance_1): their ports are opened, each is asked to identify itself, and its properties are read once. Connecting also acts on some of them: balance_1 - sends SI first, which ends a weight stream (SIR) that other software may have left running; otherwise it only reads the balance's identity, capacity and command list.
hint: Pass --yes to confirm that this is what you want.
```

(That is the answer without a terminal to ask at.) When something is wrong it says what, and what
to do:

```text
balance_1 [REAL, mettler.sics_balance]: error
  OUT OF SERVICE: cannot open serial port /dev/ttyUSB0: SerialException: [Errno 2] could not open port /dev/ttyUSB0: [Errno 2] No such file or directory: '/dev/ttyUSB0'
  hint: There is no such port. Serial ports found: /dev/ttyS0 (n/a). USB adapters get their name when they are plugged in, and it can change; on Linux the names under /dev/serial/by-id/ do not.

Not ready: see the problems above.
```

On Linux, "Permission denied" means your user may not open the port; the hint names the group to
join (usually `dialout`). When the check passes, copy the serial number it reports into the device
entry, so that labmux refuses to work with any other balance on that port:

```yaml
    identity:
      serial: "B207696838"     # the number your balance reported
```

The pin is checked only on the real instrument, not in simulation.

**Use it.** `labmux read balance_1` reads it. `labmux call balance_1 tare` asks for your approval
even though taring is of low risk: by default (`supervise_experimental: true`) labmux asks a person
before every action through an experimental driver on a real instrument (with `simulate: true`
it does not). Once your lab has checked the driver against
the instrument, a standing approval in the `safety:` section can cover chosen commands
([configuration.md](configuration.md)). The chat, the console and MCP clients now see the balance
like any other device. Before it does unattended work, read [SAFETY.md](../SAFETY.md) and
[deployment.md](deployment.md).

## Where labmux keeps things

Next to `lab.yaml`, in `.labmux/` (the state directory; `state_dir:` moves it). labmux creates it
readable by your account only (mode 0700, its files 0600):

* `audit.jsonl` and `audit.anchors.jsonl` - the audit log, a hash chain; `labmux audit verify`
  checks it, `labmux audit tail` shows the newest records;
* `estop.json` - the emergency stop latch;
* `lab.lock` - held by the process that operates the lab;
* `mcp-client-token` - the MCP client token, once `labmux serve --mcp` has run;
* `console.json` - how `labmux console` and `labmux estop` reach the running process, while it
  hosts the console;
* `results/` - command results too large to send to the model whole;
* `simulated/` - the same files for runs with `--simulate`, kept apart from the real lab's.

## Next

* [concepts.md](concepts.md) - devices, capabilities, risk, jobs, approvals, protocols.
* [configuration.md](configuration.md) - every key of `lab.yaml`.
* [faq.md](faq.md) - the questions people ask first.
