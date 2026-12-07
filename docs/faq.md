# Questions people ask first

Short answers, each with a pointer to the page that has the details. If your question is not here,
the [documentation index](index.md) lists every page by reader.

## Does it need an API key?

Only for the built-in chat with Claude: `labmux chat` and the chat in the operator console
(`labmux serve`). Sign in once with `ant auth login` (a browser sign-in to the Claude Console), or set
`ANTHROPIC_API_KEY`. The Anthropic SDK finds either by itself; labmux never asks for, stores, logs
or prints a key, and the `agent:` section of `lab.yaml` is deliberately not a place for one.

Everything else works without any account: `labmux init`, `check`, `devices`, `describe`, `read`,
`call`, `estop`, `audit`, the console without its chat (`labmux serve --no-chat`), and the MCP
server, where the model belongs to the MCP client (Claude Code, Claude Desktop, ...) and its
credentials are the client's business.

## Which models can I use?

* **The built-in chat** has two backends (`labmux plugins --group backends`): `anthropic`, which
  talks to Claude through the Anthropic Messages API, and `scripted`, which plays back a fixed
  script and exists for tests and demos. The default model is `claude-opus-5-5`; choose another
  with `--model` or `agent: {model: ...}` in `lab.yaml`.
* **Claude on other platforms** (through a cloud provider's endpoint) is possible from Python only:
  `AnthropicBackend(client=...)` accepts an SDK client you build for that platform. The
  configuration file cannot carry such a client. The tests inject only fakes; no other
  platform's client has been tried.
* **Other model providers** need a backend plugin in the `labmux.backends` entry-point group
  ([extending.md](extending.md)), or an MCP client that uses that provider's models.

Nothing in this repository has been run against the live Anthropic API: the `anthropic` backend is
tested against a fake of the SDK's wire format. Model and backend options are in [chat.md](chat.md).

## What does the model get to see?

The system prompt holds labmux's working rules for the model, the lab's `name` and `description`
and, for each device, its id, name, capabilities, whether it is simulated or has an experimental
driver, and its `notes`. Then the model sees whatever its tool calls return: device descriptions,
property readings, job results and errors. With the `anthropic` backend all of this is sent to the
Anthropic API as part of the conversation. A result larger than 16,000 characters (a spectrum, an
image) is replaced by a short preview, and the whole of it is saved in the state directory's
`results/` folder instead of being sent. Write `description` and `notes` knowing that the model
reads them.

## Can it break my instrument?

Yes, it can. labmux sends real commands to real instruments, and a command that is allowed and
approved does what it says. What labmux does about that:

* A driver and the site narrow every command to what the instrument accepts (`limits`), and a value
  outside is refused before anything is sent.
* Every command has a risk level; the lab's policy decides which levels need a person's approval
  (by default `moderate` and `high`), and by default a person approves every action through an
  experimental driver on a real instrument - which, today, means every real-instrument driver.
* Stop commands, `stop_device` and the emergency stop are never held back.

Connecting is not harmless either: it runs the driver's connect sequence, and the PyLabRobot bridge
initialises its robot (which moves) while the NE-1000 driver writes settings to its pump.
`labmux check --connect` shows what each driver declares about this before it connects, and a lab
that starts while its emergency stop is engaged connects nothing until a person resets the stop.

What it does not do: it cannot see the instrument, it cannot tell a wrong labware definition or a
missing plate from a correct one, and its emergency stop is a software stop that relies on the
driver and the instrument doing what they are told - it does not replace the instrument's own
emergency stop. No driver in this repository has been run against its instrument; the pages
under [drivers/](drivers/index.md) each have a section "Before you trust this driver" (or bridge)
listing what to check with the instrument in front of you.
[SAFETY.md](../SAFETY.md) is the full account.

## What if the model is wrong?

Assume it will be, sometimes. labmux treats a model as an untrusted requester:

* It never approves anything. Approvals come from a person: in the terminal chat, in the operator
  console, or - up to `moderate` risk - in an MCP client's dialog. No tool argument means
  "approved", and an approval holds for exactly the parameters shown to the person.
* A request that is invalid for the device (unknown command, a value out of range, a parameter
  the driver does not support) is refused with a hint before anything happens.
* An identical action repeated by the same session within 60 s goes to a person even where a
  standing approval would cover it (a retry that acts twice is a common agent failure); after a
  person declines, the same command on the same device is refused for that session for 60 s. Both
  also hold for the steps of a protocol. Rate limits cap actions, readings and refusals per minute.
* It cannot reset an emergency stop, lower a risk level or widen a limit.

What none of this catches: a request that is valid and approved but not what you meant - the
wrong wells, the wrong plate, the wrong order. Read approval prompts; they show the device, the
command, the parameters with units, the risk and why it needs a person. Setting these numbers for
your lab: [configuration.md](configuration.md).

## Can the model run arbitrary instrument commands?

Not unless you allow it. The `raw_command` capability (`send_raw_command`, which passes a text
message unchecked to the instrument) is off until the lab configuration enables it for a device
with `enable: [send_raw_command]`. It is of high risk and needs a person's approval every time,
whatever standing approvals say. No tool takes program code: a protocol (`run_protocol`) is a list
of steps - commands, waits and readings - each checked like a single command.

## How is it different from PyLabRobot, SiLA 2, or an MCP server per instrument?

* **PyLabRobot** is a Python library that drives liquid handlers and other robots at firmware
  level, from your own code. labmux does not replace it: its `pylabrobot.liquid_handler` bridge
  puts a PyLabRobot liquid handler (0.2.x API) behind labmux's `liquid_handling` capability, with
  the deck and labware fixed by the lab configuration and each request checked before PyLabRobot
  is called. The bridge has not been run against a robot.
* **SiLA 2** is a standard for how instruments offer their functions over the network; each
  instrument describes its own features. labmux's `sila2.device` bridge connects to a SiLA 2
  server, pins the feature definitions an operator reviewed, and refuses to work if the server's
  differ. Its commands are of moderate risk (high where the operator declared that labmux cannot
  stop the device) unless the configuration classifies them. It was exercised only against servers
  built with the same library (`unitelabs-sila`).
* **One MCP server per instrument** gives the model a new set of tools for every instrument, and
  whatever safety rules exist live in each server separately. labmux gives the model the same
  eleven tools for any lab, with the instruments as data it looks up, and puts every request from
  every front end through one safety pipeline, one set of approval rules, one emergency stop and
  one audit log.

A fuller comparison, including the Opentrons HTTP API, PyVISA and SCPI, and other instrument MCP
projects, is in [related-work.md](related-work.md).

## Does it run on Windows?

Tested in CI, not on a lab computer. The repository's CI runs the test suite on GitHub's Windows and
macOS runners as well as on Linux, and it passes on all three, the lab lock's `msvcrt` branch
included. Neither Windows nor macOS ran against real serial or VISA hardware, nobody has run a bench
from either, and this documentation was checked on Linux only. Try it and report what you find. On
Windows, activate the virtual environment with `.venv\Scripts\activate` instead of
`. .venv/bin/activate`, and serial ports are named `COM3` and so on.

## Do I need hardware to try it?

No. `labmux init` writes a bench of eleven simulated instruments, and 28 simulated instruments ship
in all (`examples/full_bench.yaml` has every one). Any device in a configuration can be simulated
with `simulate: true`, and the commands that open a lab take `--simulate` to simulate all of it,
with its state kept apart in `.labmux/simulated/`. Know the limits of the simulation:

* The simulated instruments do not share samples: what the liquid handler pipettes is not what the
  plate reader reads.
* Simulated time runs faster (`simulation.time_scale`, 100 in the demo).
* A real driver with an emulator of its own (the Mettler balance, the NE-1000 pump, the Opentrons
  drivers) runs unchanged against that emulator. The SiLA 2 and PyLabRobot bridges simulate
  themselves: they check each request as for real but contact no instrument. Any other driver
  (the NAMUR stirrer, the SCPI power supply) is replaced by a generic simulation of its
  capabilities, which knows only what the driver's class publishes.
* Devices that share one transport in reality each get their own emulator in simulation, so they
  do not see each other's state.

## Can I use the chat, the console and an MCP client at the same time?

One process operates a lab at a time; a second one is refused with a message that names the first.
Choose the process and let it host the rest: `labmux chat --console` (terminal chat plus console),
`labmux mcp --console` (one MCP client plus console), or `labmux serve --mcp` (console, browser chat
and an MCP endpoint over HTTP). `labmux console` opens the console of whichever process runs, and
`labmux estop` reaches it. See the [quickstart](quickstart.md).

## My instrument has no driver. What now?

Look in [drivers/index.md](drivers/index.md) first; a SiLA 2 server or a robot that PyLabRobot
supports can be reached through a bridge. For an instrument with a line-based protocol (RS-232,
TCP, VISA), a driver can often be a YAML file ([declarative-drivers.md](declarative-drivers.md));
otherwise it is a Python class ([writing-drivers.md](writing-drivers.md)). `labmux new-driver`
writes the starting point, and `labmux check --driver FILE` checks it without the instrument.

## What is recorded?

Every request, decision, approval, job and emergency stop goes to the audit log,
`.labmux/audit.jsonl` next to `lab.yaml`, as one JSON record per line, each carrying the hash of the
one before. One exception: once a session has had `max_refusals_per_minute` requests refused
within a minute (default 60), one record says so, and its further requests are refused without
a record each until the minute is over. `labmux audit verify` checks the chain and its anchors; `labmux audit tail` shows the
newest records. The log records what labmux saw and did, not what happened on the bench. What the
chain can and cannot prove: [SAFETY.md](../SAFETY.md).

## Can I use it for clinical or diagnostic work?

No. labmux is research software at version 0.1, and nothing in it has been validated for clinical
or diagnostic use.
