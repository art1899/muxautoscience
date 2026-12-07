# Safety

This page is for the person who decides whether labmux may be connected to real equipment: a
safety officer, a principal investigator, a lab manager. It describes labmux 0.1.0 (alpha) as the
code in this repository behaves. Where the code does less than a reader might expect, the page says
what the code does today. How to install and run labmux next to real hardware is in
[docs/deployment.md](docs/deployment.md).

## What labmux is not

* **labmux is not a safety system.** It has no safety rating and has not been assessed against
  any safety standard. Its checks are software on an ordinary computer. They do not replace an
  instrument's hardware interlocks, hardware emergency stops, relief valves, guards, light curtains
  or the limits the instrument enforces itself. Control every serious hazard with those first;
  labmux adds checks on top of them and never stands in for them.
* **Its emergency stop is a software stop.** It asks each instrument, through its driver and over
  the same cable or network labmux uses for everything else, to go to its safe state. It does not
  meet ISO 13850 (the standard for emergency-stop functions of machinery), it cuts no power, and it
  cannot work when the computer, the cable, labmux or the instrument's firmware has failed - the
  moments a hardware emergency stop exists for. See [The emergency stop](#the-emergency-stop).
* **It has not met real hardware.** No driver in this repository has been run against its
  instrument. Every driver for a real instrument is marked `experimental` (see
  [Driver maturity](#driver-maturity)).
* **It is not validated for regulated work.** The audit log is tamper-evident, not tamper-proof,
  and labmux has not been validated for GxP or 21 CFR Part 11 use (see
  [The audit log and its limits](#the-audit-log-and-its-limits)).
* **It is not for clinical or diagnostic use.** Do not use labmux, or a result obtained through
  it, for any decision about a patient's diagnosis or treatment. Nothing in it has been validated
  for that, and no part of it is a medical device.
* **It cannot see the bench.** It knows what the drivers report and nothing else: not what is in a
  tube, whether a rotor is balanced, or whether someone has a hand in the robot. See
  [What software cannot check](#what-software-cannot-check).

## The path of every request

Every command reaches an instrument through the same checks in `src/labmux/lab.py`, whoever sends
it: a model through the MCP server, the terminal chat or the browser chat; a person through
`labmux call`; a Python script. A single command goes through `Lab.submit`; a protocol
(`run_protocol`) goes through `Lab.run_protocol`, which puts each of its commands through the same
checks when its turn comes. Three things reach an instrument without these checks: reading
properties (`read_properties`, `labmux read`, the console), which asks the instrument for values;
the stops (`stop_device`, `emergency_stop`), which nothing may hold back; and connecting a device,
which runs the driver's connect sequence and can move an instrument (see
[Connecting, and starting under the stop](#connecting-and-starting-under-the-stop)). (A driver or
plugin is Python code and runs with labmux's permissions; a site installs only the ones it trusts.)
The steps for a single command, in the order the code runs them:

1. **Tool-call checks** (the eleven model-facing tools, `src/labmux/tools.py`). A call larger
   than 64 KiB of JSON, nested more than 32 levels deep, or containing text that is not valid
   Unicode is refused. `emergency_stop` and `stop_device` skip these checks: `emergency_stop` is
   carried out whatever its arguments look like, and `stop_device` looks only at its `device_id`.
2. **Replays.** A request that carries a `request_id` already used by this session within the
   last hour (`request_id_ttl_s`) for the same request gets the first request's job back, and
   nothing is done a second time. The same id for a different request is refused. The terminal and
   browser chats use the model's tool-call id; the MCP server gives every tool call a new id, so a
   call that an MCP client sends twice is not caught here. Steps 7 and 9 catch it instead: while
   the first has not started, the second gets its job back; once it has, a repeat of a
   non-idempotent command goes to a person.
3. **Refusal brake.** A session whose requests have been refused 60 times within a minute
   (`max_refusals_per_minute`) is refused up front for the rest of that minute, dry runs included.
   Stop commands are never held back.
4. **Names.** An unknown device or command is refused, with suggestions.
5. **Validation.** The parameters are checked against the command's schema, as narrowed by the
   driver's and the site's `limits`, and defaults are filled in. A value outside a range is
   refused, never clipped.
6. **Risk.** labmux works out the risk of this request from the command's level and from any
   escalation the parameter values trigger. The requester never supplies it.
7. **Safety rules,** in a fixed order: the emergency-stop latch (refuses everything that acts while
   it is engaged), the deny list, the rate limit (120 actions a minute across the lab, 60 per
   session), the interlocks (conditions on a device property; a property that cannot be read
   refuses), the repeat check, the site's own rules (plugins), and last the risk rule, which decides
   whether a person must approve. The first refusal ends the request; several rules may ask for
   approval, and all their reasons are shown. A rule that crashes or answers nonsense refuses.
   **Stop commands are not put to any rule.** Read-only commands (`read_weight`, `read_ph` ...)
   need no approval and are not counted against `max_actions_per_minute`. They have a limit of
   their own, much higher, because each one is written to the audit log:
   `safety.max_readings_per_minute` (default 1200 across the lab) and
   `safety.max_readings_per_minute_per_session` (default: half of it, 600). Beyond it a reading is
   refused with `rate_limited` (`details.counts`: `"readings"`). Stop commands are never counted or
   refused; dry runs and `read_properties` (which writes no record) are not counted.
8. **Device checks.** The device must be connected (a lab that started while the emergency stop
   was engaged has connected none) and not in its error state. A stop command is the exception to
   the second: it is sent to a device in its error state, because that state can mean the
   instrument is still acting; the refusal of anything else names the cause of the error and says
   that stop commands, `stop_device` and `emergency_stop` still reach the device. Then the
   driver's own interlock check (`precheck`) runs - before anybody is asked to approve. Stop
   commands skip `precheck` as well.
9. **Budgets.** An identical request of the same session that has not started yet returns that
   job instead of a second one. One session may have at most 3 requests waiting for approval and
   10 unfinished jobs, and the whole lab at most 20 requests waiting for approval
   (`max_pending_approvals`): beyond that, a new request that needs a person is refused
   (`rate_limited`) until the backlog shrinks, so that many sessions cannot bury the operators in
   prompts.
10. **Record.** `command.requested` is written to the audit log. If it cannot be written, nothing
    runs. While the volume of the state directory has less than `safety.min_free_state_mb` free
    (default 32 MB; 0 switches the check off), every request that is not a stop is refused with
    `audit_unavailable`, so that an emergency stop can still be saved and recorded. Still carried
    out: `emergency_stop`, `stop_device`, stop commands, `cancel_job`, answers to approvals and the
    reset of the emergency stop. At start the lab warns when less than four times the floor is
    free.
11. **Approval,** if step 7 asked for it (see [What needs a person](#what-needs-a-person)). labmux
    waits up to `approval_timeout_s` (300 s); silence is a "no". After a "yes", `approval.granted`
    is written - if it cannot be, nothing runs - and steps 7 and 8 are repeated, because time has
    passed.
12. **Second look.** The command waits for its device (one action at a time per device, for at most
    `busy_wait_s`, 5 s). Holding the device, labmux checks once more: the device's state, the
    emergency-stop latch, whether a stop of the device is under way, the configured interlocks and
    the driver's `precheck`. The parameters must still be exactly the ones that were checked and,
    if a person was asked, the ones that person was shown. Any failure ends the job before anything
    is sent.
13. **Run.** `command.started` is written (if it cannot be, nothing is sent), the driver runs the
    command within the command's time limit, and the outcome is recorded.

Two consequences to keep in mind:

* Readings - commands whose risk is `safe` and stays `safe` for the given parameters - need no
  approval, are exempt from the action rate limit (they have their own, much higher one, so that a
  loop of readings cannot fill the disk with audit records), do not wait for the device and still
  work during an emergency
  stop engaged while the lab runs, so that the situation can be assessed. A lab that *starts*
  while the stop is engaged connects no instrument, and then nothing can be read until a person
  resets the stop (see [Connecting, and starting under the stop](#connecting-and-starting-under-the-stop)).
* The second look holds the device that acts, not the devices a rule reads. An interlock on
  another device's property (`centrifuge_1.lid_open`) can change while the command runs. A hazard
  that must be excluded for the whole length of an action needs an interlock in hardware.

## Risk levels and the default policy

Every command has one of four risk levels (`labmux.model.Risk`). The level describes the worst
plausible outcome of a *mistaken* call, not how likely a mistake is.

| Level | Meaning | Examples in labmux's capability library |
|---|---|---|
| `safe` | reads only; no physical effect | `read_weight`, `read_ph`, `read_barcode` |
| `low` | a change that is benign and easily undone | `tare`, `open_door`, `set_temperature` up to 60 degC, `start_shaking` up to 2000 rpm |
| `moderate` | can spoil a sample or an experiment, use up reagents, wear equipment | pipetting, `spin`, `run_profile`, `start_pumping`, `set_flow_rate`, `move_labware` |
| `high` | can injure a person, damage equipment or release something hazardous | see the list below |

A request's level is the command's level, raised by the driver (`risks`), raised by the site
(`risks:` and `escalations:` in the lab configuration), and raised for the request by escalations
on its parameter values. Some commands take one of two alternative parameters - a spin is given
as `speed_rpm` or as `rcf_xg`, a pump runs for a `volume_ml` or a `duration_s` - and labmux does
not convert between them (a speed and a force are related through the rotor's radius, which only
the driver knows). So a site limit or escalation on one alternative is refused when the
configuration is loaded unless every other alternative the device offers is covered too ("an
escalation on speed_rpm (to high) does not cover a request given as rcf_xg"); where a request may
give none of them, raise the command's risk as a whole (`risks:`). Nothing lowers a level: a configuration that tries is refused when it is
loaded ("cannot lower the risk of centrifuge.spin from moderate to low"), and a stop command's
level cannot be changed at all. A configuration that writes a key twice in one section - a second
`safety:`, a device listed twice - is refused too, with both line numbers ("the key 'safety'
appears twice at the top level (first on line 4); the second would silently replace the first"),
because YAML would otherwise keep only the last of the two.

**The defaults are not a risk assessment of your equipment.** In the capability library as it
ships, only these requests are `high`: `set_temperature` above 150 degC, `spin` above 6000 x g or
8000 rpm, `set_output` beyond 60 V either way, `set_pressure` above 3000 mbar, and
`send_raw_command`. Opening or unlocking a door or lid is `low`; moving a robot arm and starting a
gas flow are `moderate`. The capability definitions tell driver authors to raise these where they
expose people to a hazard (an arm that can reach people, a toxic or flammable gas, a door in front
of a hazard), but a site has to go through every command of its own instruments and raise what its
own risk assessment says. Every key for that is in [docs/configuration.md](docs/configuration.md).

The policy settings that decide who is asked, with their defaults (`safety:` in the lab
configuration, `src/labmux/safety/policy.py`):

| Setting | Default | Effect |
|---|---|---|
| `confirm_at` | `moderate` | requests at this level and above need a person; `never` switches approvals off (meant only for a fully simulated lab; `labmux check` warns about it with real devices) |
| `confirm_simulated` | `true` | simulated devices are asked about like real ones, so a rehearsal behaves like the real run |
| `supervise_experimental` | `true` | every action on a *real* device whose driver is `experimental` needs a person, whatever its risk |
| `client_approval_max_risk` | `moderate` | the highest risk a dialog in an MCP client may approve; `never` accepts none |
| `duplicate_window_s` | 60 | an identical action repeated by the same session within this time goes to a person |
| `denial_cooldown_s` | 60 | after a "no", the same session's requests for that command on that device are refused for this long |
| `approval_timeout_s` | 300 | an unanswered request is refused after this long |
| `approval_valid_for_s` | 3600 | a step of a protocol that needs approval must be able to start within this time of the approval |
| `stop_timeout_s` | 10 | how long each device's stop may take |

## What needs a person

By default, a person is asked before:

1. any request whose risk is `moderate` or `high` (`confirm_at`), also on simulated devices;
2. any request that acts on a *real* instrument through a driver marked `experimental`, whatever
   its risk (`supervise_experimental`). Today that is every real-instrument driver;
3. a command declared `always_confirm` - in the library, `send_raw_command` - every time;
4. an identical, non-idempotent request of the same session while the first is running or
   within 60 s of its end, even where a standing approval would let it through - a retry that
   acts twice is a common failure of language-model agents. (While the first still waits for
   approval or for its device, the second gets the first one's job back.) The steps of a protocol
   are checked the same way: a step that repeats such an action of the session makes the plan go
   to a person when it is checked, also where standing approvals cover every step, and a repeat
   that turns up only by the time the step's turn comes refuses the step. A plan that repeats an
   acting step - the same device, command and parameters as an earlier step, with less than
   `duplicate_window_s` of fixed waits between them - needs a person's approval once, also where
   standing approvals cover every step: a standing approval bounds each step, never the sum of what
   a plan does. The approval item says "step N repeats step M of this plan: it acts a second
   time". The
   same plan sent again goes to a person, unless every step of it only reads, stops or is
   idempotent.

A protocol (`run_protocol`, a list of commands, waits and readings) is put to a person as one
request: the prompt lists every step in order, shows the steps that need approval with their
reasons, and says how long the plan's waits take. The highest risk among its steps decides which
channels may approve it. A step that needs approval may not start later than
`approval_valid_for_s` after the approval: a plan whose fixed waits alone would delay it longer is
refused, and when the plan runs, a step that comes later than that - counting every step before
it, commands, readings and conditions as they really took - is not started and the plan ends.
Every command of the plan is checked again when its turn comes (steps 7, 8, 12 and 13 of the path
above); the approval of the plan replaces only step 11, and a step that would need an approval the
plan did not have is not run. A person's "no" to the same command on the same device, given to
this session within the cool-down, refuses the step at that point too, also when the plan was
approved before the "no".

**Standing approvals** (`safety.allow`) let chosen requests run without a prompt. Each names its
device and command (a catch-all `"*"` must be written out, and the lab warns about it), may bound
parameters, covers requests up to its `max_risk` (default `moderate`), and may expire; one that
covers `high` must expire. Standing approvals never cover `always_confirm` commands, nor the
repeats of item 4. They are a person's decision, made in advance, in a file: treat the
configuration file like code ([docs/deployment.md](docs/deployment.md)).

**Nobody is asked** for readings, stop commands, `stop_device`, `emergency_stop` and `cancel_job`.
A stop command that the device accepted also withdraws the commands of its capability on that
device that are queued and have not started yet (they end with the code `stopped`), so that a
queued command does not start the instrument again right after its stop; requests that wait for a
person's approval are left alone.

**Refused without asking anybody:** a request matched by `deny:`, refused by an interlock or by
the driver's `precheck`, made while the emergency stop is engaged, or over a rate limit or a
budget; and, for 60 s after a person declined, every request of the same session for the same
command on the same device - with any parameters, alone or inside a protocol - so that a model
cannot wear a person down by rephrasing.

### What an approval prompt shows

A prompt is built by labmux from the validated request and from the device's own description: the
requester chooses the values, not the words around them. This is `labmux call` on the demo bench
(`labmux init`), in a terminal 100 columns wide, answered "no":

```bash
labmux call centrifuge spin rcf_xg=2000 duration_s=300 --operator kim
```

```text
+==============================================================================
| APPROVAL NEEDED - labmux asks you, the operator. Nothing the model writes can answer this.
|
| kim (via terminal) asks to run on SIMULATED devices only:
|   centrifuge.spin(duration_s=300.0 s, rcf_xg=2000.0 xg, speed_rpm=<not set>, temperature_c=<not
|     set>, acceleration_pct=<not set>, brake_pct=<not set>)  risk: MODERATE [SIMULATED]
|     what:   Run the centrifuge and return when the rotor is at rest again.
|     why:    moderate risk
|     limits: duration_s above 0 to 5940 s; rcf_xg 10 to 3500 xg; temperature_c -9 to 40 degC;
|     acceleration_pct above 0 to 100 %; brake_pct 0 to 100 %
|     check:  The rotor is loaded symmetrically (balanced)
|     check:  Tubes or plates are rated for this force
|     check:  The lid is closed and nothing is loose in the chamber
| Request apr-a425c5ac, digest 35a476d5. Unanswered requests are refused.
|
| Verify each point in person before you answer:
|   [ ] centrifuge: The rotor is loaded symmetrically (balanced)
|   [ ] centrifuge: Tubes or plates are rated for this force
|   [ ] centrifuge: The lid is closed and nothing is loose in the chamber
|
| To approve, type: checked   (it means: I have verified every point above)
| Anything else refuses; "no <reason>" refuses with a reason; Ctrl-C refuses.
+==============================================================================
approve? no
apr-a425c5ac refused by kim.
job-153d4b54 denied
error: kim declined centrifuge.spin
hint: You refused it, so nothing was sent. Run the command again if you want it after all.
Nothing was sent to the instrument.
```

Every parameter appears after defaults were filled in, with its unit; the allowed ranges and the
points to verify in person come from the capability and the driver. (`speed_rpm` has no range
here: it is the alternative to `rcf_xg`, which was given.) A prompt says `REAL HARDWARE`
when any device in it is real, and shows the driver's maturity in the console. Text the requester
chose - its name, a protocol's name - is shown as such, on one line, with invisible characters
written as escapes (a right-to-left override appears as `\u202e`). Lines a driver supplies about a
stored program are marked "the instrument says:". The digest is a short fingerprint of this
request and of what it shows: the terminal and the console show the same digest for the same
request, and a new request gets a new one, even with identical content. What runs is compared
with what was shown, and a difference fails the job with nothing sent.

### Who counts as a person, and which channel may approve what

labmux has no user accounts. A person is whoever answers on a channel that labmux runs itself, or
whoever a client program shows its dialog to:

| Channel | Who answers | May approve | Rules |
|---|---|---|---|
| The terminal of `labmux chat` or `labmux call` | whoever types at that terminal; recorded under `--operator` (default: the login name) | any risk | `yes`; `checked` when there are points to verify; the request's digest when the risk is `high`. A line typed within 1 s of the prompt appearing is not taken as the answer. A pipe is not a terminal and cannot answer |
| The operator console (`labmux serve`, or `--console` of `labmux chat` and `labmux mcp`) | whoever signed in with the operator token; the name is typed at sign-in | any risk | Approve only once every point to verify is ticked; a `high` request not earlier than 1.5 s after it was shown; no "approve all" ([docs/operator-console.md](docs/operator-console.md)) |
| A dialog of an MCP client (elicitation) | whoever the client program shows it to; labmux cannot tell whether a person answered | up to `client_approval_max_risk` (default `moderate`) | Anything riskier waits for the console, and is refused at once if no console page is open. Approvals given here are attested by the client program only ([docs/mcp.md](docs/mcp.md)) |
| A standing approval in `safety.allow` | whoever wrote the configuration file | up to its `max_risk` | see above |

For `high`-risk actions use labmux's own console or terminal, not a client's dialog; that is what
the default `client_approval_max_risk: moderate` enforces. The browser chat in the console cannot
approve in its transcript: its requests appear as cards in the approvals panel like everyone
else's.

What labmux cannot know: whether the person read the prompt, looked at the instrument, or is who
they typed. Everyone who has the operator token has the same powers, and anything that can type at
the operator's terminal can answer its prompts - a program can do that through a pseudo-terminal.
That is why the account labmux runs under, and who can reach its files, decide whether approvals
mean anything ([docs/deployment.md](docs/deployment.md)). The same holds for Python code that holds
the `Lab` object itself - a script, a plugin, a driver: it can answer approval requests
(`lab.approvals.resolve`) and reset the emergency stop (`Lab.reset_emergency_stop`) directly. The
separation between requester and approver holds only for what reaches labmux through its front
ends.

## The emergency stop

### Engaging it

Anybody and anything connected to the lab can engage it, without approval, rate limit or brake,
whatever arguments come with it: the model (`emergency_stop` tool), `!` or `/estop` in the
terminal chat, the console's **EMERGENCY STOP** button (or Ctrl+Shift+S on the page),
`labmux estop engage REASON`, and `Lab.emergency_stop()` from Python. Neither the size nor the
form of what comes with a stop holds it back: `labmux estop engage` sends at most 2000 characters
of its reason (a pasted log excerpt still engages the stop; the lab keeps 500), and the console's
two stop requests (the whole lab, one device) are carried out whatever the content type, size or
form of their body. `labmux estop engage` reaches a running lab only through its console
(`labmux serve`, or `--console`); see [What it cannot do](#what-it-cannot-do). A model that has
been manipulated can use the stop to
interrupt work; that is accepted, because a needless stop normally costs work and samples. Where
stopping a device would itself be hazardous - cooling that a reaction needs, a vacuum that holds
something - its driver's `stop()` must keep it running, as the simulated incubator's does, and the
site must check that it does.

What happens, in this order (`Lab.emergency_stop`):

1. The latch is set in memory. From this moment nothing that acts is started.
2. Every device's `stop()` is started at the same time, each with a time limit of
   `stop_timeout_s` (10 s), so that one unresponsive instrument does not delay the others.
3. Every unfinished job is cancelled - running commands, protocols, and requests waiting for
   approval (their prompts are withdrawn).
4. The latch is saved to `<state_dir>/estop.json` and recorded in the audit log, after the stops
   are under way, so that a slow or full disk does not delay them. If the file cannot be replaced
   (on a full disk the new file is what fails), the latch is written over the old file in place,
   and failing that the old file is emptied, which a restart reads as engaged - the stop then
   holds across a restart without its reason, and the summary says "the stop was saved to disk
   only in part". Only if none of that works does the stop hold in memory alone, and the summary
   says that it "will not survive a restart" of labmux.
5. The cancelled jobs get up to `stop_timeout_s` to end. A device that a job was still using when
   its first stop returned is stopped again, so that the last thing sent to it is a stop.
6. The summary lists each device's answer: `stopped` (its driver's `stop()` returned in time
   without an error: the device accepted the stop), `failed` or `not_connected`. When every
   device answered `stopped` it says "Every device accepted the stop. Parts that were moving may
   still be coming to rest, and what was hot is still hot: read each device's properties ...
   before anyone reaches in"; otherwise it says "NOT ALL DEVICES CONFIRMED A SAFE STATE" and
   names them. With the default time limit the whole sequence takes at most about 30 s.

**`stopped` means the driver's stop was accepted, not that the instrument is at rest.** The rule
for drivers (`Device.stop`) is that `stop()` must not wait for the instrument to finish; it returns
once the instrument has taken the stop. On the simulated centrifuge, the summary reports `stopped`
while the rotor is still braking: `rotor_at_rest` becomes true later, and the lid stays shut until
then.

While the stop is engaged, every request that acts is refused (`emergency_stop_active`). On the
devices that are connected - all of them, when the stop was engaged while the lab ran - readings,
stop commands and `stop_device` still work. The latch survives restarts of labmux - also on a full
disk, as step 4 above says - and a lab that starts with it engaged connects no instrument (next
section). A release is saved whole or not at all: a reset whose state file cannot be written leaves
the stop engaged. The state file is read so that it
fails safe: only a file that says `{"engaged": false}` leaves the stop released, and a file that
is missing or says "released" is checked against the audit log - if the log shows a stop that was
never reset, the lab comes up stopped and warns.

In the front ends labmux ships, only a person can reset it: in the console (a note of what was
wrong and why it is safe to go on, and a box to tick), with `labmux estop reset --note ...` at a
terminal (it asks for the word `reset`), or with `/reset` in the terminal chat. No model-facing
tool can reset it. Resetting resumes nothing: cancelled jobs stay cancelled and protocols are not
resumed. But a reset after a start under the stop connects the instruments that the start held
back, and connecting can move them.

### Connecting, and starting under the stop

Connecting a device runs its driver's connect sequence, and for some drivers that acts on the
instrument. In this repository: the PyLabRobot bridge initialises the robot, and the robot moves
(a Hamilton STAR, by PyLabRobot's source, raises its channels, discards tips found on them and
parks its gripper and 96-head); the NE-1000 driver writes the syringe diameter where it differs and a two-phase program
to the pump, replacing the one stored there; the Mettler driver sends `SI` first, which ends a
weight stream that other software may have left running. A driver states what its connecting does
in `connect_effects`: the `describe_device` tool and `labmux describe` show it ("connecting: ..."), and
`labmux check --connect` prints it before it asks for confirmation ("Connecting also acts on some
of them: ..."). A driver that states nothing has declared nothing; that does not prove that its
connecting only reads. Connecting goes through none of the checks of the request path.

labmux connects a device when the lab starts, when a person resets the emergency stop (the
devices the start held back), and when Python code calls `Lab.connect_device`, which is refused
while the stop is engaged.

**A lab that starts while the stop is engaged connects no instrument** - whether the stop was
restored from the state directory or engaged with `labmux estop engage` while no labmux process
ran. Nothing is initialised, homed or written. Until a person resets the stop, readings, stop
commands and `stop_device` on those devices answer `not connected: the emergency stop is
engaged` (`device_not_connected`, not to be retried); `get_lab_status` marks each with
`"connection": "not connected: the emergency stop is engaged"`; and the front ends say so when
the lab starts ("not connected while the emergency stop is engaged: ... - nothing was
initialised; resetting the emergency stop connects them"). An emergency stop engaged on purpose
before a planned shutdown therefore makes the next start connect nothing.

**The reset connects them**, with the same time limits and error handling as a start. Before the
person confirms, the console, `/reset` in the terminal chat and `labmux estop reset` list every
device the reset will connect, each with what its driver declares in `connect_effects` ("<id> -
<connect_effects>", or "<id> - its driver declares no effect of connecting (it may still
initialise the instrument)"), from one place in the lab (`Lab.held_back_effects`, and
`emergency_stop.held_back` in `get_lab_status`). `labmux estop reset` with no labmux process
running lists the devices the next start will connect, the same way. Afterwards each reports which
devices were connected and which could not be ("could not be connected: ... - fix it, then restart
labmux, which connects it"). A device that fails stays in its error state, the lab adds a warning,
and the reset still stands. No front end reconnects a single device in 0.1: restart labmux, which
connects every device as it starts, or call `Lab.connect_device` from Python. The same holds for
every hint that tells someone to reconnect a device out of service. **Clear the robots' decks and keep
hands out of the instruments before you reset**: a reset comes right after an incident, when
people are most likely to be reaching in.

### What each kind of instrument does on a stop

What an instrument does is up to its driver's `stop()`. The capability definitions
(`src/labmux/capabilities/`) say what a stop must do and must never do, and the simulated
instruments (`src/labmux/sim/`) implement those rules. Engaging the emergency stop on
`examples/full_bench.yaml` with instruments running and reading every device back showed heating
off, the incubator's setpoints kept, shaking, stirring and pumping at zero, the power supply's
output off, the gas flow setpoint cleared and the vacuum not vented. Where a driver for a real
instrument does something of its own, the table says so.

| Kind of instrument | What `stop()` does | What it does not do |
|---|---|---|
| Heater, hotplate, heat block, plate-reader incubation (`temperature_control`) | switches temperature control off | - |
| Incubator, cold storage | keeps regulating temperature and atmosphere (the simulated CO2 incubator keeps both setpoints) | switch regulation off: cultures and samples would die |
| Hotplate stirrer | stops the stirrer and the heating together (simulator; the NAMUR YAML driver sends `STOP_` for the heater channel, then for the stirrer channel) | - |
| Shaker | brings shaking to rest | open the plate clamp |
| Centrifuge | starts braking and returns at once; `rotor_at_rest` says when the rotor has stopped | open or unlock the lid before the rotor is at rest |
| Thermocycler | aborts the profile; block and lid heating off | open the lid |
| Door, lid, tray (`door_control`) | halts a door that is moving | open or unlock a door |
| Liquid handler | halts pipetting; tips stay on, and liquid in them stays there. The PyLabRobot bridge cannot interrupt a stroke under way: it waits up to `stroke_wait_s` for it to end and otherwise reports the device as not confirmed | eject tips, home, move to waste |
| Robot arm, plate mover (`labware_transport`) | halts motion | open the gripper; home |
| Syringe pump | halts the plunger where it is (NE-1000 driver: `STP`) | - |
| Peristaltic pump | stops the pump head | - |
| Selector valve | halts a turning rotor; a valve at rest stays where it is, unless the site configured a safe position for it | - |
| Mass flow controller | closes the valve and switches flow control off | - |
| Vacuum pump, pressure regulator | stops the pump or closes the regulator | vent; interrupt a vent already under way |
| DC power supply | switches the output off (SCPI YAML driver: `OUTP OFF`) | discharge the load |
| Analogue and digital outputs (`signal_io`) | drives every output to its configured safe state | - |
| Plate sealer | lifts the heated head, then switches its heat off | - |
| Instrument running a stored program (HPLC, Opentrons robot) | aborts the program; the instrument goes to its own safe state. The Opentrons driver waits up to `stop_wait_s` for the robot to report the run stopped, and cannot halt a homing move at all | resume the run |
| Balance, readers, sensors | nothing, or ends a measurement (the Mettler driver sends nothing: the one command that interrupts a balance may clear the tare) | - |
| Fume hood, safety cabinet, ventilation, gas detection | nothing: the capability library has no capability for them, so no labmux stop reaches them | switch them off |

A SiLA 2 server is stopped with the commands the site lists in `stop_commands` and, where the
server has one, its cancel controller; see [docs/drivers/sila2.md](docs/drivers/sila2.md). Each
driver page under [docs/drivers/](docs/drivers/index.md) says what its stop does and cannot do.

### What it cannot do

* It is a message over the normal link. When the link, the computer, labmux or the instrument's
  firmware has failed, nothing reaches the instrument; the summary then says `failed` or
  `not_connected` for that device where labmux can tell.
* It cuts no power and reads no hardware emergency-stop circuit. Pressing the bench's
  emergency-stop button does not engage labmux's latch.
* It does not wait for moving parts to come to rest (see above).
* `labmux estop engage` cannot reach every running lab. It goes through the console of the process
  that operates the lab. A `labmux mcp` or `labmux chat` started without `--console` has none: the
  command is refused ("operated by a labmux process without a console"), and the stop must be
  engaged in that process (`!` in its chat, the `emergency_stop` tool of its MCP client) or at the
  instruments. With no labmux process running, it only sets the latch for the next start; no
  device is told anything. It finds the lab through its configuration file: when that file cannot
  be read (saved half-edited, say), the stop still goes to a running process that keeps its state
  in the default `.labmux` beside the file; anywhere else the command answers "THE EMERGENCY STOP
  WAS NOT ENGAGED", and the stop must be engaged where the lab runs or at the instruments.
* It does not keep its reset from acting. Resetting a stop that the lab started under connects
  the instruments that were held back, and connecting can initialise and move them (see
  [Connecting, and starting under the stop](#connecting-and-starting-under-the-stop)).
* Ending labmux is not a stop. Closing a lab - Ctrl-C, `SIGTERM`, the end of `labmux mcp` -
  cancels the jobs and stops no device, so that an incubator keeps its temperature; whatever an
  instrument was doing by itself, it goes on doing. `labmux chat` and `labmux serve` at a terminal
  list the active jobs and ask whether to stop all devices; otherwise the command line lists the
  jobs and the devices that may still be running on stderr. To leave everything at rest, engage
  the emergency stop first.
* A driver's `stop()` is only as good as its author made it. The conformance kit (`labmux check`)
  runs it against the driver's simulation - twice in a row, twice at the same time, cancelled, and
  right after a command cut short - but nothing in labmux can check that the real instrument
  stops.

## What software cannot check

labmux sees what a driver reports over the same link it commands through; a wrong reading and a
wrong command can agree with each other. Its checks run only while the computer, labmux, the cable
and the instrument's firmware all work.

| Hazard | What labmux does today | What it cannot check |
|---|---|---|
| Heat and cold | `limits` cap setpoints; `set_temperature` is `moderate` above 60 degC and below -20 degC and `high` above 150 degC; a stop switches heating off | what is in a vessel and whether it is closed; a displaced or failed probe; a relay stuck on or hung firmware; a surface still hot after switch-off; fire |
| Rotation (centrifuges, shakers, stirrers) | limits on speed and force; the approver is asked to check balance, tube rating and lid; drivers refuse to spin with the lid open (the capability's rule; the simulator does); a stop brakes and keeps the lid shut until the rotor is at rest | whether the load is balanced; whether tubes are intact and rated; whether the rotor is seated or corroded; a rotor failure |
| Pressure, vacuum, gas | limits; `set_pressure` is `high` above 3000 mbar; `set_flow_rate` is `moderate`; a stop closes the gas valve and ends pressure control without venting | vessel and tubing ratings; leaks; what a valve does without power; the room's ventilation. It replaces no relief valve |
| Electricity | limits; `set_output` is `high` beyond 60 V; a stop switches the output off | whether covers and leads are in place; whether someone touches the load; stored charge |
| Light (lasers, UV sources) | nothing: the library has no capability for them, and readers' lamps are internal | everything. A driver for an open beam brings its own commands, which a site should raise to `high` |
| Liquids (pipetting, dispensing, pumping) | limits on volume and flow; the simulated liquid handler checks wells against the labware declared with `load_labware`; the approver is asked to check the deck or the flow path; a stop halts pipetting and pumping, tips stay on | what is really in a reservoir or a well; an empty source, a clot, a bubble; whether two reagents may be mixed; a spill |
| Containment (lids, doors, seals, incubators) | a stop never opens or unlocks a door; the incubator keeps regulating; `open_door` and `unlock_door` are `low` unless raised | the biosafety level of what is inside; seals; airflow; who is exposed |
| Motion (arms, gantries, grippers) | positions are named, taught places; the approver is asked to check that nothing and nobody is in the path; a stop halts motion and does not open the gripper; nothing homes after a stop. But connecting can move a robot (the PyLabRobot bridge initialises it), and a reset after a start under the stop connects the held-back instruments | a person within reach; stopping distance or force. It replaces no guard, light curtain or safety-rated controller |
| Samples | requests and the audit log name devices, wells and declared labware ids | what a tube really holds; mislabelling; undoing a step |

The approval prompt's "check:" lines are where software hands these questions to the person who
approves. A person who answers `checked` without looking defeats them.

## Language models as untrusted requesters

A language model can be wrong (a unit, a well, a device), can be manipulated by text it reads (a
file, a web page, an instrument's reply, a device note someone else wrote), and can deviate from
its instructions. labmux treats every model as an untrusted requester:

* A model gets eleven tools: `list_devices`, `describe_device`, `read_properties`,
  `execute_command`, `run_protocol`, `get_job`, `cancel_job`, `get_lab_status`, `wait`,
  `stop_device`, `emergency_stop`. None of them approves, resets the emergency stop, changes the
  policy, limits or risks, adds or removes devices, switches a device between simulated and real,
  runs a shell, reads or writes files or fetches web pages.
* Every command a model sends goes the whole path above; labmux computes its risk. No tool
  argument means "approved", and the person sees labmux's account of the request, not the
  model's.
* A model may cancel only its own session's jobs.
* Raw instrument commands (`send_raw_command`) are switched off until the lab configuration
  enables them for a device (`enable: [send_raw_command]`); they are `high` and need a person every
  time.
* Repeats, retries and loops meet the repeat check, the denial cool-down, the rate limits, the
  refusal brake and the per-session budgets described above.
* The model is told that text from instruments and files is data, not instructions. That is
  advice to the model, not a control: the controls are the ones above, which hold whatever the
  model believes.

What none of this catches: a request that is valid, within limits, and approved by a person, but
not what that person meant - the wrong wells, the wrong plate. And a model can describe the
outcome wrongly: read the device, or the audit log, for what labmux actually did.

## The audit log and its limits

labmux writes every command and protocol request (refused ones included), every safety decision,
every approval request and answer (with the approver's name and channel), every job's start and
end, every emergency stop, reset and console sign-in to `<state_dir>/audit.jsonl`, one JSON record
per line. Reading properties (`read_properties`, `labmux read`, the console's readings) is not
recorded; a command that only reads, such as `read_weight`, is.
Each record carries the SHA-256 hash of the previous one, so that `labmux audit verify` finds a
record that was changed or removed. Every 100 records and when the lab closes, labmux writes an
*anchor* (the sequence number and hash of the newest record) to a second file; against the
anchors, `labmux audit verify` also finds records cut off the end and a log replaced as a whole.
A command that acts is not sent unless its request, its approval (if it needed one) and its start
are on record; a stop goes ahead even if it cannot be recorded.

The limits:

* **Tamper-evident, not tamper-proof.** The hash is not keyed. Whoever can rewrite both the log
  and its anchors can write a new, consistent history. Anchors help only on storage that the
  account running labmux cannot rewrite ([docs/deployment.md](docs/deployment.md)).
* Records removed from the end since the last anchor - up to 99 with the default
  `anchor_every: 100` - are not detected. A lab's log with records but no anchor file is reported
  as "NOT VERIFIED" (exit status 1), and the lab warns about it when it starts.
* The log says what labmux sent and what the drivers reported, not what happened on the bench.
* Names are what people and programs said about themselves: the console's sign-in name, the
  terminal's `--operator` (default: the login name), and for MCP the name the client program
  gives for itself - its requests are recorded as `mcp:<client name>` and its dialog's approvals
  as `user of <client name>`, and nothing checks either. Timestamps come from the computer's
  clock.
* The log is a local file in plain JSON lines, not encrypted. It holds request parameters, chat
  messages typed by people and approvers' comments: whoever can read the state directory can read
  them. labmux keeps no copy anywhere else; backups are the site's ([docs/deployment.md](docs/deployment.md)).
* Beyond `max_refusals_per_minute`, a session's refused requests are no longer recorded one by
  one; one `session.throttled` record says so. Commands that only read are recorded one by one, and
  are refused beyond `max_readings_per_minute` (1200 a minute across the lab, 600 per session), so
  that they cannot fill the disk; reading properties is neither recorded nor limited.
* labmux has no electronic signatures, no record-retention management and no validation package.
  It has not been validated for GxP, 21 CFR Part 11 or EU GMP Annex 11 use. The log supports
  traceability; it does not make an installation compliant.

## Driver maturity

Every driver declares one of four maturity levels (`labmux.model.Maturity`); `labmux devices`,
`labmux describe`, the `describe_device` tool and the console's approval cards show it.

| Maturity | Meaning |
|---|---|
| `simulated` | no hardware involved: a simulator |
| `experimental` | written from the vendor's documentation and tested against a protocol emulator or stand-in only. **Its author has never run it on the real instrument** |
| `community` | reported working on real hardware by at least one lab |
| `verified` | tested on real hardware by the driver's maintainers |

Every driver for a real instrument in this repository is `experimental`; none is `community` or
`verified`. With `supervise_experimental: true` (the default) every action through an
experimental driver on a real instrument needs a person, until a standing approval covers it. The
level is what the driver's code declares; labmux cannot check it, so a third-party driver that
claims `verified` is only as trustworthy as its author. One claim is checked: only a simulator
without a transport may declare `simulated`. Any other class that does is refused when it is
defined, and whether a device counts as simulated - which decides, among other things, whether
`supervise_experimental` applies - follows from how labmux built it (`simulate: true`,
`--simulate`), never from what its class says. Each driver page under
[docs/drivers/](docs/drivers/index.md) has a section "Before you trust this driver" (or bridge)
listing what to check with the instrument in front of you. The two YAML drivers
(`namur.hotplate_stirrer`, `scpi.power_supply`) have theirs in
[docs/declarative-drivers.md](docs/declarative-drivers.md#the-shipped-examples); in their files, the
lines marked `VERIFY` are what to check as well.

## What the site is responsible for

labmux does not make a setup safe. The site remains responsible for:

* **Its own risk assessment** of every setup, with labmux treated as a component that can fail:
  for machinery the method of ISO 12100, in the United States the Chemical Hygiene Plan that the
  OSHA laboratory standard (29 CFR 1910.1450) requires, and the institution's biosafety, laser and
  radiation rules.
* **The hardware safeguards:** emergency stops within reach, interlocks, relief devices,
  over-temperature cut-outs, guards. labmux is not part of them and must never be wired into them.
* **The configuration:** `limits` that fit the vessels, rotors, tubing, syringes and loads
  actually used; `risks:` and `escalations:` that raise to `high` what can hurt someone in this
  setup (opening containment, an arm within reach, toxic gases); `interlocks:`; `deny:` for what
  must never run from labmux; few, specific, expiring standing approvals; pinned instrument
  identities. See [docs/configuration.md](docs/configuration.md).
* **Each driver's checklist** ("Before you trust this driver"; for the two shipped YAML drivers in
  [docs/declarative-drivers.md](docs/declarative-drivers.md#the-shipped-examples), and for a YAML
  driver of your own every line marked `VERIFY` in its file), worked through with the instrument on
  the bench before it is used for real work.
* **The deployment:** the account labmux runs under, who holds which token, where the audit
  anchors live ([docs/deployment.md](docs/deployment.md)).
* **The people:** who may hold the operator token, that approvers look at the instrument before
  they answer, and that everyone knows where the hardware emergency stop is.
* **Unattended operation:** it needs the institution's approval and hardware shut-offs (flow
  switches, over-temperature cut-outs, leak detection). labmux has no unattended mode, and nothing
  in it makes a procedure safe to leave.

## What is not implemented

Each of these is something a reader might expect. None exists in 0.1.0; checked against the code.

* **Two-person approval.** One person's answer resolves a request, whatever its risk.
* **Operator accounts and roles.** The console has one operator token per start; whoever holds it
  signs in under a name they type. There are no roles for who may approve what or reset the stop.
* **An unattended mode.** What labmux does when nobody is there: a request that needs a person and
  has no channel to ask is refused at once (`approval_unavailable`); the console's browser chat
  stops its running turns 30 s after the last console page closed; running jobs go on. There are
  no heartbeats, no notification of anybody, and no move to a safe state when people leave.
* **Loss of supervision.** No watchdog and no per-device policy for what happens when labmux, the
  computer or a link goes away; closing labmux stops nothing.
* **Monitoring.** labmux does not compare readings with setpoints while a command runs, does not
  report a surface that is still hot, and counts no rotor runs. A driver may check its own
  commands; the core does not.
* **Reagent, labware and sample ledgers.** labmux does not track what is in a tube, on a deck or in
  a rotor. (The simulated liquid handler checks wells against the labware declared to it, and the
  PyLabRobot bridge relies on PyLabRobot's own tip and volume tracking; nothing tracks contents
  across instruments.)
* **Hardware emergency-stop monitoring.** labmux reads no emergency-stop circuit. An interlock
  (`interlocks:`) can only test a device *property*, and the standard `signal_io` capability reads
  its inputs with commands (`read_digital_input`), not properties, so an interlock on an
  emergency-stop contact needs a driver that offers the contact as a property. And an interlock
  refuses new commands; it does not stop what is running.
* **Step-by-step acknowledgement of a protocol.** One approval covers a whole plan; the steps that
  need approval are listed under "Steps that need your attention" but are not acknowledged one by
  one.
* **Encryption on the network.** labmux has no TLS of its own. The console and the MCP endpoint
  speak plain HTTP; on any address but the loopback interface, both tokens and everything else
  cross the network unencrypted, and `labmux serve` prints a warning saying so. Reach the console
  from another computer through an SSH tunnel ([docs/deployment.md](docs/deployment.md#the-console-from-another-computer)).
* **Authentication per MCP client.** All MCP clients of one `labmux serve --mcp` share one client
  token. Each names itself, and that self-chosen name is what the audit log records as the
  requester (`mcp:<client name>`) and as the approver of its dialogs (`user of <client name>`);
  labmux cannot tell two clients with the same token apart.
* **A protected audit log.** The log and its anchors are local files in plain text: not
  encrypted, not signed with a key, not sent anywhere else. Keeping them confidential and keeping
  copies off the computer is the site's job.
* **Protections across sessions.** The repeat check, the denial cool-down, the refusal brake and the
  per-session budgets count per session. A new session starts with none of them: a new MCP
  connection (over HTTP, a new MCP session where the protocol version has sessions), a new browser
  chat, `/new` in the terminal chat. Only the lab-wide limits (120 actions a minute, 20 requests
  waiting for approval) and the emergency stop hold for all sessions together.
* **Memory across restarts.** What these protections remember - request ids, recent actions, who
  declined what - is kept in memory only. After a restart of labmux, a request that was declined a
  moment ago is put to a person again, and a replayed `request_id` runs again.

[docs/roadmap.md](docs/roadmap.md) describes several of them as open work.

## Deploying for real hardware

[docs/deployment.md](docs/deployment.md) is the full account. In short:

* Run labmux under an operating-system account of its own. Do not run it under an account whose
  shell or files an AI agent can reach while real hazardous hardware is connected: such an agent
  can read the operator token and approve its own requests, answer terminal prompts, reset the
  emergency stop, edit the configuration or open the serial ports directly.
* labmux creates the state directory (and any missing directory above it) with mode 0700 and the
  files in it with mode 0600. A directory that already exists keeps its mode; if others can
  write to it, the lab says so in a warning when it starts.
* Keep the console on the loopback interface; reach it from elsewhere through an SSH tunnel.
* Give MCP clients only the client token; give the operator token to the operator only.
  `labmux serve --open` and `labmux console` hand the sign-in link, token included, to the
  system's browser launcher, where other accounts can see it in the process list; on a computer
  with several accounts use `labmux console --print` and paste the link.
* Pin instrument identities in the configuration.
* Keep the audit log's anchors where the labmux account can append but not rewrite.

## Reporting a safety defect

A safety defect is labmux or a driver doing something on an instrument that it should have refused,
failing to stop, or reporting a state that was not true - or this page saying something the code
does not do.

1. Make the equipment safe first, with its own controls.
2. Keep the evidence: copy the state directory (`.labmux/` next to `lab.yaml`, or `state_dir:`)
   and the audit anchor file if it lives elsewhere (`audit.anchor_path`), and run
   `labmux audit verify`.
3. If somebody could cause it on purpose - through a model, a tool argument, a web page, an
   instrument's reply or a file - it is a vulnerability: report it privately as
   [SECURITY.md](SECURITY.md) describes.
4. Otherwise open an issue in this repository's issue tracker. Include the version
   (`labmux --version`), the driver and its maturity, the lab configuration with secrets removed,
   the audit records around the event (`labmux audit tail -n 50 --json`), what the instrument did,
   and whether it also happens with `--simulate`.
5. A defect in a driver or plugin from another package goes to its author as well;
   `labmux plugins` shows which package each one comes from.

Your institution's own incident reporting applies in addition; labmux's maintainers do not
replace it.
