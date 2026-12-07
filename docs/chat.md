# Chat: a model operating the lab

`labmux chat` puts a language model in front of the lab in one terminal window. You type requests;
the model works through the same eleven tools an MCP client gets; and the same terminal is where
you approve what needs approval and where you stop everything. The operator console has a browser
chat built on the same parts (see [The browser chat](#the-browser-chat) below).

The model is Claude through the Anthropic API unless you choose otherwise. The Anthropic backend
has not been run against the live API in this repository: its tests drive it against a fake of the
SDK's wire format. Every transcript on this page was recorded with the `scripted` backend, which
plays back fixed replies and contacts nothing. The lines at the left margin are what labmux prints;
the indented model lines are the script's, not something a real model is promised to say.

How to install and start it on the demo bench is in [quickstart.md](quickstart.md#way-one-the-terminal-chat).

## Starting it

```bash
labmux chat
```

It reads `./lab.yaml` (or `-c PATH`, or `$LABMUX_CONFIG`), starts the lab, and prints a banner:

```text
╭──────────────────────────────────────────────────────────────────────────────╮
│ labmux chat - lab "Demo bench" - SIMULATED - no real hardware                │
│ 11 device(s); model: scripted-demo                                           │
╰──────────────────────────────────────────────────────────────────────────────╯
Type ! and Enter to stop everything (software stop; it does not replace the hardware emergency stop).

! stops everything · /help lists the commands · the left margin is labmux
>
```

The dim line above the first prompt is a reminder of the keys that matter. `REAL HARDWARE` takes
the place of `SIMULATED - no real hardware` when any device is real (in red on a colour terminal).
If the emergency stop is engaged when the chat starts (it survives restarts), the banner says so:

```text
THE EMERGENCY STOP IS ENGAGED (the operator stopped everything before leaving): nothing that acts will run until /reset.
```

A lab that starts while the stop is engaged connects no device - connecting initialises an
instrument, and for some that makes it move - so nothing can be read from them until the stop is
reset. `/status` and `/devices` say so, and `/reset` lists the devices it will connect before it
asks, each with what its driver declares connecting does (`connect_effects`), and says which it
connected afterwards. On the demo bench, after `/quit` had stopped everything:

```text
> /status
lab: Demo bench
EMERGENCY STOP ENGAGED by pat: the operator stopped everything before leaving
devices:
  liquid_handler: disconnected (not connected: the emergency stop is engaged)
  plate_reader: disconnected (not connected: the emergency stop is engaged)
  heater_shaker: disconnected (not connected: the emergency stop is engaged)
  centrifuge: disconnected (not connected: the emergency stop is engaged)
  balance: disconnected (not connected: the emergency stop is engaged)
  thermocycler: disconnected (not connected: the emergency stop is engaged)
  plate_sealer: disconnected (not connected: the emergency stop is engaged)
  hotplate: disconnected (not connected: the emergency stop is engaged)
  ph_meter: disconnected (not connected: the emergency stop is engaged)
  titrant_pump: disconnected (not connected: the emergency stop is engaged)
  incubator: disconnected (not connected: the emergency stop is engaged)
active jobs: 0
pending approvals: 0

> /reset
What connecting does, as each driver declares it:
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
Releasing the emergency stop lets commands run again. It also connects balance, centrifuge, heater_shaker, hotplate, incubator, liquid_handler, ph_meter, plate_reader, plate_sealer, thermocycler, titrant_pump, which were not connected while it was engaged: connecting initialises an instrument, and for some that makes it move. Why is it safe to continue? (one line; an empty line cancels)
? deck cleared, rotor checked
Type the word reset to release the emergency stop (anything else cancels).
? reset
[lab] The emergency stop was reset by pat.
The emergency stop was released by pat.
Connected: balance, centrifuge, heater_shaker, hotplate, incubator, liquid_handler, ph_meter, plate_reader, plate_sealer, thermocycler, titrant_pump
```

The demo's instruments are simulations, whose drivers declare nothing; a driver for real hardware
says what its connecting does (the PyLabRobot bridge: it initialises the robot, which moves). A
device that cannot be connected is listed as `!! <id> could not be connected: ... - fix it, then
restart labmux, which connects it (no front end reconnects a single device).`; it stays in its
error state, and the reset still stands.

Options: `--backend NAME` and `--model NAME` choose the model (below), `--operator NAME` is the name
recorded as approver and as the actor of your slash commands (default: your user name),
`--show-thinking` prints the model's reasoning where the provider gives it (indented and marked
`  : `), `--console [PORT]` also hosts the operator console (below), `--simulate` replaces every
device by its simulation, and `-p TEXT` runs one request and exits.

## Reading the screen

A blank line separates the parts of the conversation: your line, the model's text, each tool call,
the prompt. Lines at the left margin are labmux's own: the banner, tool calls, notices, and approval
prompts. Everything the model writes is indented by two spaces, with terminal control characters
removed, and long lines are broken and indented again before the terminal would wrap them. So model
text can never appear at the left margin or draw an approval frame. On a colour terminal the
model's text is lightly formatted: `**bold**` is bold and `` `code` `` coloured (without the marks),
a heading is bold; lists and tables are shown as written. Without colour, the text is exactly as
the model wrote it.

A tool call and its outcome:

```text
● execute_command(centrifuge.close_door)
  ⎿ job-392c5545 succeeded
```

The call is one line at the left margin: a bullet, the tool's name and its arguments in a short
form. The outcome is on the next line, indented behind a corner mark: for a call that worked, the job
and its status (or the result, shortened to 100 characters; `/jobs JOB` shows everything); otherwise
`refused` (the lab turned it down), `failed`, `stopped`, `not run` or `no result` first, in red on a
colour terminal. There the bullet is grey while the call runs and then takes the outcome's colour:
green when it worked, red when it was refused or failed, yellow when it was not run or was stopped.
When something came between a call and its outcome - an approval prompt, a command you typed - the
call's line is shown again above its outcome. The model's text cannot start a line with the corner
mark (it is shown as `?`), so an outcome line is always labmux's. `/jobs` marks each job with a
bullet in the colour of its status.

On a terminal whose character set has no such characters (the chat checks the terminal's encoding),
the same screen is drawn in plain ASCII:

| Unicode | ASCII | Meaning |
|---|---|---|
| `●` | `*` | a tool call; a job in `/jobs` |
| `⎿` | `->` | the outcome of the tool call above |
| `╭─╮ │ ├─┤ ╰─╯` | `+-+ \| +-+ +-+` | a frame: the banner, an approval prompt |
| `·` | `-` | between the parts of the hint above the first prompt |

Events the current call did not cause -
a job ending in the background, a stop from the console - are printed as one line starting with
`[lab]`. A line starting with `!!` is an error notice; when an instrument did not confirm its safe
state it is framed by a row of `!` so that it cannot be missed.

## A session

Recorded on the demo bench, with a scripted model that closes the centrifuge lid and asks to spin.
Lines after `>`, `approve?` and `?` were typed:

```text
> Spin the tubes for ten minutes at 2000 x g.

● execute_command(centrifuge.close_door)
  ⎿ job-392c5545 succeeded

● execute_command(centrifuge.spin duration_s=600 rcf_xg=2000 wait_s=0)

╭──────────────────────────────────────────────────────────────────────────────╮
│ APPROVAL NEEDED - labmux asks you, the operator. Nothing the model writes    │
│     can answer this.                                                         │
├──────────────────────────────────────────────────────────────────────────────┤
│ model:scripted-demo (via chat) asks to run on SIMULATED devices only:        │
│   centrifuge.spin(duration_s=600.0 s, rcf_xg=2000.0 xg, speed_rpm=<not set>, │
│       temperature_c=<not set>, acceleration_pct=<not set>, brake_pct=<not    │
│       set>)  risk: MODERATE [SIMULATED]                                      │
│     what:   Run the centrifuge and return when the rotor is at rest again.   │
│     why:    moderate risk                                                    │
│     limits: duration_s above 0 to 5940 s; rcf_xg 10 to 3500 xg;              │
│         temperature_c -9 to 40 degC; acceleration_pct above 0 to 100 %;      │
│         brake_pct 0 to 100 %                                                 │
│     check:  The rotor is loaded symmetrically (balanced)                     │
│     check:  Tubes or plates are rated for this force                         │
│     check:  The lid is closed and nothing is loose in the chamber            │
│ Request apr-467fea11, digest 24543aa2. Unanswered requests are refused.      │
├──────────────────────────────────────────────────────────────────────────────┤
│ Verify each point in person before you answer:                               │
│   [ ] centrifuge: The rotor is loaded symmetrically (balanced)               │
│   [ ] centrifuge: Tubes or plates are rated for this force                   │
│   [ ] centrifuge: The lid is closed and nothing is loose in the chamber      │
├──────────────────────────────────────────────────────────────────────────────┤
│ To approve, type: checked   (it means: I have verified every point above)    │
│ Anything else refuses; "no <reason>" refuses with a reason; Ctrl-C refuses.  │
╰──────────────────────────────────────────────────────────────────────────────╯
approve? checked
apr-467fea11 approved by pat.

● execute_command(centrifuge.spin duration_s=600 rcf_xg=2000 wait_s=0)
  ⎿ job-5994e85f running

  The centrifuge is spinning at 2000 x g for ten minutes.

> /jobs
● job-392c5545 centrifuge.close_door succeeded
● job-5994e85f centrifuge.spin running 16%
(/jobs JOB shows all of one job)

> !
EMERGENCY STOP - stopping every device now.
[lab] job-5994e85f centrifuge.spin cancelled: emergency stop
Accepted the stop: balance, centrifuge, heater_shaker, hotplate, incubator, liquid_handler, ph_meter, plate_reader, plate_sealer, thermocycler, titrant_pump
Every device accepted the stop. Parts that were moving may still be coming to rest, and what was hot is still hot: read each device's properties (read_properties: speeds, temperatures, outputs) before anyone reaches in - a device's 'state' only says whether a labmux job holds it. The lab stays stopped until a human operator resets it.
Cancelled jobs: job-5994e85f
The emergency stop stays engaged until an operator resets it (/reset). It is a software stop: use the hardware emergency stop if anything still moves.

> /reset
Releasing the emergency stop lets commands run again. Why is it safe to continue? (one line; an empty line cancels)
? test of the stop; nothing is loaded
Type the word reset to release the emergency stop (anything else cancels).
? reset
[lab] The emergency stop was reset by pat.
The emergency stop was released by pat.

> /quit
```

(The simulated centrifuge spins no tubes; the simulated instruments do not share samples either.)

## Approval prompts

A request at or above the lab's `confirm_at` risk (see [configuration.md](configuration.md)) stops
in a frame like the one above, written by labmux from the request as the lab validated it: its
title, the request, the points to verify in person and how to answer, parted by rules. The
model's turn waits while the frame is open. What approves depends on the request; anything else
refuses, an empty line included:

| The request | To approve, type |
|---|---|
| risk below `high`, no points to verify | `yes` |
| risk below `high`, with points to verify in person (`check:` lines) | `checked` |
| risk `high` | its digest, for example `41bd36c4` (shown in the frame) |

Case and surrounding blanks do not matter; `y`, `ok` and `approve` do not approve. `no <reason>`
refuses and records the reason. Ctrl-C refuses. A request nobody answers expires after
`approval_timeout_s` (300 s by default) and nothing runs. A high-risk frame ends:

```text
├──────────────────────────────────────────────────────────────────────────────┤
│ Risk HIGH: to approve, type the digest of this request, 41bd36c4 (it makes   │
│     you read the request above).                                             │
│ Anything else refuses; "no <reason>" refuses with a reason; Ctrl-C refuses.  │
╰──────────────────────────────────────────────────────────────────────────────╯
approve? 41bd36c4
apr-3f2a4448 approved by pat.
```

A line that arrives less than one second after the frame appeared is not taken as the answer (a
model can time a request to catch a "yes" you were typing for something else). labmux says:

```text
(That line came before the request above could be read, so it is not taken as the answer. Read the request, then answer.)
```

While a frame is open, `!` still stops everything, `/stop-turn` refuses and interrupts the turn,
other slash commands run and the frame is shown again; `/quit`, `/new` and `/reset` are not run -
labmux asks you to answer the request first. If the request is withdrawn or expires before you answer, labmux says so, and for 5
seconds afterwards lines that look like an answer (`yes`, `no ...`, a digest) are discarded instead
of being sent to the model.

Approvals given here are recorded as given by the operator at the terminal (channel `terminal`).
The terminal is one of labmux's own channels, so it may approve any risk; an MCP client's dialog
may not (see [mcp.md](mcp.md#approvals)).

## The emergency stop

`!` and Enter - or `/estop REASON` - engages the lab's emergency stop at once, whatever the chat is
doing: while the model writes, while a tool runs, while an approval frame is open. Every job is
cancelled and every device is told to stop; then the model's turn is interrupted. labmux prints
which devices accepted the stop (`Accepted the stop: ...`, followed by the lab's reminder that
parts that were moving may still be coming to rest) and, for any that did not, a line starting
`!!` with `DID NOT CONFIRM A SAFE STATE`. The stop stays engaged, across restarts, until a person resets it
with `/reset` (it asks why it is safe to continue, then for the word `reset`), in the console, or
with `labmux estop reset`. The model is told that the stop was engaged and that it must not work
around it.

This is a software stop. It reaches only what labmux controls, through the drivers, and it does not
replace the hardware emergency stop of an instrument; see [SAFETY.md](../SAFETY.md).

With input from a pipe, `!` lines in it act like typed ones. In one-shot mode (`-p`, below) with
input that is not a terminal, nothing is read at all, and the banner says so:

```text
No keyboard is read here (the input is not a terminal), so ! is not available: Ctrl-C interrupts the turn, and only the hardware emergency stop stops the instruments.
```

## Commands

Slash commands act as you, the operator, directly on the lab - never through the model. `/help`
prints this list:

```text
Commands (they act as you, the operator, directly on the lab - never through the model):
  !  or  /estop [reason]  emergency stop: every job is cancelled and every device stopped, at once
  /reset                  release the emergency stop (asks why it is safe, then for the word reset)
  /status                 emergency stop, devices, active jobs, pending approvals
  /devices                the devices of this lab
  /device ID              everything about one device
  /jobs [JOB]             recent jobs; with an id, all of that job
  /stop DEVICE            stop one device and cancel its jobs
  /cancel JOB             cancel one job
  /stop-turn              interrupt the model's turn (jobs keep running)
  /save NAME [JOB]        save a protocol's steps as an automation (default: this chat's last protocol)
  /load NAME              show a saved automation and hand its steps to the model with your next message
  /automations            the saved automations
  /new                    start a fresh conversation with the model
  /help                   this list
  /quit                   leave (Ctrl-D too)
Ctrl-C interrupts the model's turn and refuses an open approval; at the prompt, twice within 2 s leaves.
Lines from the model are indented; lines at the left margin come from labmux.
The emergency stop here is a software stop: it does not replace the hardware emergency stop.
```

When you stop a device or cancel a job, the model is told in a note. `/status` also lists the
lab's warnings and the approvals that wait for an answer elsewhere (from an MCP client, say).
A line typed while the model is still working is not sent: labmux says so and points to
`/stop-turn`.

**Ctrl-C** does one thing at each point: it refuses an open approval (and interrupts the turn),
cancels an open question such as the reset note, interrupts a running turn, and at the idle prompt
tells you how to leave; a second Ctrl-C within 2 seconds leaves. Interrupting a turn does not touch
the lab: jobs keep running, and labmux says so:

```text
[interrupted] The turn was interrupted; the lab was not. Jobs keep running: /jobs lists them, /cancel JOB or /stop DEVICE stops one, ! stops everything.
```

## Saved automations

A protocol that worked can be kept under a name and used again. `/save NAME` saves the steps of
the last protocol the model ran in this chat (or `/save NAME JOB` those of any protocol job;
`--replace` overwrites a name that is taken) to `automations/NAME.yaml` next to `lab.yaml`. A
name is lower-case letters, digits, `-` and `_`. `/automations` lists what is saved.

`/load NAME` prints the steps in plain words and attaches them to the next message you type:

```text
> /load elisa-dilution
> make it a 1:3 dilution and shake for a minute first
```

Nothing runs from a saved file by itself. The model receives your words and the steps, and submits
them - changed or not - with `run_protocol`, so the dry run, every safety check and every approval
apply exactly as for a new request. `/load -` drops what `/load` attached. The operator console
offers the same as **Save**, **Run again** and **Modify** (`/api/automations`, see
[the operator console](operator-console.md)).

## Leaving

`/quit`, Ctrl-D or a double Ctrl-C closes the lab. Closing cancels the jobs that are still active
and stops no device, so labmux lists them first and asks once:

```text
> /quit
1 job(s) are still active:
  job-9ea0a9c1 centrifuge.spin running 1%
Leaving closes the lab: these jobs are cancelled and NO DEVICE IS STOPPED.
Devices that may still be running: centrifuge.
Stop all devices now? [y/N]
? y
[lab] job-9ea0a9c1 centrifuge.spin cancelled: emergency stop
Accepted the stop: balance, centrifuge, heater_shaker, hotplate, incubator, liquid_handler, ph_meter, plate_reader, plate_sealer, thermocycler, titrant_pump
Every device accepted the stop. Parts that were moving may still be coming to rest, and what was hot is still hot: read each device's properties (read_properties: speeds, temperatures, outputs) before anyone reaches in - a device's 'state' only says whether a labmux job holds it. The lab stays stopped until a human operator resets it.
Cancelled jobs: job-9ea0a9c1
The emergency stop stays engaged until an operator resets it (labmux estop reset, or /reset in the next chat). It is a software stop: use the hardware emergency stop if anything still moves.
```

`y` engages the emergency stop, which then stays engaged: the next start connects no device until
a person resets it (see [Starting it](#starting-it)). Any other answer leaves without stopping
and names the devices that may still be running. Without a terminal there is no question: the list
goes to stderr.

## One request: `-p`

```bash
labmux chat -p "What is on the bench?"
```

runs one turn, prints one end line - `[turn finished: end]` (exit code 0) or how else it ended,
for example `[turn finished: limit]` (exit code 1) - and leaves. There are no slash commands and
no approval prompts in this mode: a request that needs approval is refused unless an operator
console is open to answer it. `!` still works when the input is a keyboard. From a scripted model asking to heat the demo heater-shaker to 65 degC:

```text
● execute_command(heater_shaker.set_temperature temperature_c=65)
  ⎿ refused job-7fcc94af denied: heater_shaker.set_temperature needs human approval (risk: moderate), but no approval channel is attached (Ask the operator to run the labmux console, to use an interactive chat, or to add a standing approval for this command to the lab's safety policy. Do not retry until then.) waiting_s=0.1

  It needs approval.

[turn finished: end]
```

When the input is a pipe rather than a terminal (without `-p`), lines are taken one after the
other, each waiting for the one before, and nothing can be approved.

## The chat and the console together

```bash
labmux chat --console
```

hosts the operator console in the same process, on `127.0.0.1:8765` (or `--console PORT`), and
prints its sign-in link before the banner. An approval request from the chat then shows in both
places; the first answer counts. The
console also offers its browser chat, with the same model settings. One process operates a lab at
a time, so use this instead of a second program when you want both.

## Choosing the model

The model comes from `--backend` and `--model`, else from the `agent:` section of `lab.yaml`, else
the default: backend `anthropic` with model `claude-opus-5-5`. The backends labmux knows:

```bash
labmux plugins --group backends
```

```text
backends (2):
  anthropic  (built in)
  scripted  (built in)
```

`scripted` follows a script and needs no account; from the command line it has no script, so its
first reply is `!! The script has no more steps: this scripted model has nothing further to say.`
It is for tests and for programs that give it a script (see `labmux.agent.ScriptedBackend`). A
backend from a plugin package appears in this list too; [extending.md](extending.md) shows how one
is written.

**Credentials for Claude.** Sign in once with `ant auth login` (a browser sign-in to the Claude
Console), or set `ANTHROPIC_API_KEY`. The backend lets the `anthropic` SDK find either; labmux never
asks for, stores or prints a key. The `anthropic` SDK is optional; the `[all]` install includes
it, and on its own, in a checkout of this repository:

```bash
pip install '.[chat]'
```

**The `agent:` section.** Everything in it is read by the front ends; nothing in it changes what
the lab allows. A complete example (it validates with `labmux check`):

```yaml
# lab.yaml
labmux: 1
lab:
  name: Bench with chat settings
devices:
  heater_shaker:
    driver: sim.heater_shaker
agent:
  backend: anthropic
  model: claude-opus-5-5
  instructions: Answer in German. Report temperatures in degC with one decimal.
  options:
    effort: high
    cache_ttl: 1h
  limits:
    max_tool_calls_per_turn: 30
    max_actions_per_turn: 10
    max_repeated_failures: 2
```

* `instructions` (up to 8000 characters) are added to the lab's own instructions for the model.
* `options` go to the backend's constructor unchanged. For `anthropic` they are `max_tokens`
  (default 64000), `effort` (`low` to `max`; default `medium`), `cache_ttl` (`5m` or `1h`),
  `fallbacks` (`server`, `client`, `retry` or `off`: what happens when the model declines a
  request), `retry_model`, `system_notes`, `auto_cache` and `thinking_display` (`summarized` or
  `omitted`). The docstring of `labmux.agent.anthropic` says what each does. Never put a key here.
* `limits` are described next.

`labmux check` checks the `agent:` section without creating the backend, so it needs no
credentials. With `max_turns` for a limit and `efort` for `effort` in the example above:

```text
lab.yaml: PROBLEMS in the agent section. Lab "Bench with chat settings" - SIMULATED - no real hardware - 1 device(s).
error: agent.limits: there is no limit 'max_turns' (The limits are: max_actions_per_turn, max_repeated_failures, max_tool_calls_per_turn.)
error: the model backend 'anthropic' does not accept these settings: got an unexpected keyword argument 'efort' (check agent.options and agent.model)

sim.heater_shaker (device heater_shaker): ok

Not ready: see the problems above.
```

It exits with status 1, and `labmux check --json` lists the same under `agent_problems`.

## Limits per turn

One turn is everything the model does between your message and its final reply. Each turn has
three limits (defaults in brackets):

* `max_tool_calls_per_turn` (50): tool calls of any kind.
* `max_actions_per_turn` (25): calls that are not read-only, not counting dry runs.
* `max_repeated_failures` (3): the same call failing the same way this many times in a row ends the
  turn. A call the lab turned away because its device was busy is not counted.

When a limit is reached, the calls not run are answered as `limit_reached`, the turn ends
(`[turn ended: limit]`) and you decide. Requests to stop are counted but never refused. The limits
are a brake on a model that has lost its way, not a safety mechanism; that is the lab's policy.

Other rules every turn keeps: tools run only when a reply stopped for tool calls (a cut-off,
refused or failed reply runs nothing); the calls of one reply run one at a time, in order, and
after a failed call the rest of that reply is answered `skipped` - except reads and stops, and an
`emergency_stop` runs before the other calls of its reply; arguments reach the lab exactly as the
model wrote them. The full list is the docstring of `labmux.agent.loop`.

## Other platforms and your own program

From the command line the `anthropic` backend always uses the SDK's default client, that is the
Claude API. `AnthropicBackend` also accepts a client built elsewhere (`client=`), which is how
Claude on other platforms would be used (the SDK's `AsyncAnthropicBedrock`,
`AsyncAnthropicVertex`, `AsyncAnthropicFoundry`); `fallbacks`, `system_notes` and `auto_cache` then
have to be set to what that platform supports. None of these clients has been tried with labmux.
This needs a program of your own; the terminal chat is `labmux.chat.run_chat`:

```python
import asyncio

from labmux.agent import ScriptedBackend, call
from labmux.chat import run_chat
from labmux.config import build_lab
from labmux.tools import Toolset


def new_backend():
    # Replace by, for example:
    #   AnthropicBackend(client=your_platform_client, fallbacks="off", system_notes=False, auto_cache=False)
    return ScriptedBackend([call("get_lab_status"), "The lab status is above."])


async def main() -> int:
    lab = build_lab("lab.yaml")
    async with lab:
        return await run_chat(lab, Toolset(lab), new_backend, operator="pat")


raise SystemExit(asyncio.run(main()))
```

`run_chat` calls `new_backend` once at the start and again for every `/new`. A backend for another
model provider implements `labmux.agent.ModelBackend`; [extending.md](extending.md) covers that.

## What is recorded

The lab's audit log (`labmux audit tail`, see [concepts.md](concepts.md)) gets, for a chat:

* every message you type, as `chat.message` with role `user`, up to 2000 characters (longer ones
  are cut and their length noted). In the terminal chat the record names the model as actor
  (`model:<model name>`) and the source `chat`; your name is not in it;
* every request the model makes and its outcome (`command.requested`, `command.succeeded`, ...),
  with the model as actor;
* every approval with its approver and channel (`approval.granted`, approver `pat`, channel
  `terminal`), and your slash commands as you (`estop.engaged`, `estop.reset` with your note);
* an interrupted or broken-off turn, with what was in progress and what was not run.

What the model says is not written to the audit log.

## The browser chat

The operator console (`labmux serve`) has a browser chat with the same model settings: the
conversation in the middle of the console page. Its layout is described in
[operator-console.md](operator-console.md#the-chat). It differs from the terminal chat in these
ways:

* **Approvals are answered on the console's card, never by a message.** A request from the browser
  chat appears as the console's approval card, framed in the conversation under the tool call that
  waits for it (or in "Waiting for your decision" above the message box, when the page cannot tell
  which call it belongs to). It is the same card, with the same rules, as for any other request;
  typing "yes" in the chat approves nothing.
* The conversation lives in the server, not in the browser tab: a reload shows the same
  transcript, and several tabs can follow one chat.
* The lab is told that the model asks: actor `model:<model name>`, source `web-chat`. Who started
  the chat and who typed each message is recorded too (`chat.created`, `chat.turn`, with
  `operator`).
* Limits: at most 8 chats, 2 turns running at the same time across all chats, 8000 characters per
  message, 5000 transcript entries per chat (older ones are dropped, and a reader who asks for them
  is told).
* **Nobody watching, no actions.** When no console page has been open for 30 seconds, running turns
  are interrupted and new messages are refused (`nobody_watching`). Jobs already running go on.
* "Stop the model" interrupts the turn; as in the terminal, jobs keep running.

`labmux serve --no-chat` leaves the chat out. If the backend cannot even be created (an unknown
backend name, a wrong option), `labmux serve` warns `the browser chat is not available: ...` and
serves the console without it; a problem that shows only when a conversation starts (missing
credentials, a missing SDK) is reported when a chat is opened.
