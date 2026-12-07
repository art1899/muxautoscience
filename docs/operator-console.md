# The operator console

The operator console is labmux's own web page for the person responsible for the lab. Whatever a
request came through - the browser chat, the terminal chat, an MCP client, a script - this is where
a person sees it, approves or refuses it, stops a device or the whole lab, and resets the emergency
stop. A model cannot write to it: it has no tool that reaches the console, and the console takes
nothing from a model as an instruction.

The screenshots on this page are real: Chromium (through Playwright) at 1280 pixels wide, against
the simulated demo bench from `labmux init`, with a scripted model in the chat.

## Starting it

The process that operates the lab hosts the console. Any of these does:

```bash
labmux serve
```

```bash
labmux chat --console
```

```bash
labmux mcp --console
```

`labmux serve` is the console on its own (plus the browser chat, and with `--mcp` an MCP endpoint;
see [mcp.md](mcp.md)). The other two add it to the terminal chat ([chat.md](chat.md)) and to an MCP
client's server. All three listen on `127.0.0.1:8765` unless told otherwise (for `labmux serve`,
`--port` or `server.port` in `lab.yaml`; for the other two, `--console PORT`) and print a sign-in
link to stderr:

```text
Operator console: http://127.0.0.1:8765/#token=...
  This link signs you in; it is shown only here. 'labmux console' opens it again.
```

`labmux serve --open` opens the link in your browser. From another terminal, while the lab runs:

```bash
labmux console
```

opens the running lab's console (`--print` prints the link instead). It reads the link from
`console.json` in the lab's state directory (file mode 0600), which exists only while the console
runs. Without a running process it says so:

```text
error: no labmux process is running this lab, so there is no console to open
hint: Start the lab with 'labmux serve' (or 'labmux chat --console', 'labmux mcp --console').
```

The console listens on this computer only. `labmux serve --host ADDRESS --allow-remote` serves it
on a network, without TLS; read [deployment.md](deployment.md) before you do that.

### Behind a forwarding proxy (GitHub Codespaces)

A proxy that forwards the port under another address - GitHub Codespaces serves port 8765 as
`https://<codespace>-8765.app.github.dev` - needs one explicit setting, `--public-url URL` (on
`labmux serve`, `labmux chat --console` and `labmux mcp --console`) or `server.public_url` in
`lab.yaml`; the option wins. It does exactly this: the address's `host[:port]` joins the console's
allowed `Host` values and its origin the allowed origins; the printed sign-in link (and
`labmux console --print`) uses it; an `https` address makes the session cookie `Secure`; and the
page itself may be opened by a link in another site's page (the terminal of a Codespace runs in
the editor's page, so clicking the sign-in link there is such a navigation), while the API stays
closed to other sites. No proxy
header (`X-Forwarded-Host`, `X-Forwarded-Proto`, `Forwarded`) is read for any decision, and every
other check of the console stays. The URL is a scheme and a host with an optional port, nothing
else. labmux prints a warning naming it: whoever can open that address and has the sign-in link
operates the lab, and TLS is the business of the proxy. `.devcontainer/start-demo.sh` works out the
address from `CODESPACE_NAME` and `GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN`.

## Signing in

![The sign-in form after opening the link: the code has been taken from the link, only the name is asked for.](img/console-signin.png)

The link carries the operator token after `#token=`. The page takes it from there, removes it from
the address bar at once, and asks for your name. The token is what authenticates you; the name is
a label for the record ("approved by pat via console") that nobody checks. The browser remembers
the name, never the token. A page opened without the token shows a field for it ("Sign-in code").

* The token is new every time the lab's process starts. Anyone who has it can do everything the
  console can do, so do not paste the link anywhere.
* After 5 wrong tokens within a minute, further wrong tokens are answered "too many attempts" for
  a while. The right token is accepted at any time, so that nobody can lock the operator out by
  guessing.
* A session lasts until you sign out, until the process ends, or 12 hours without a request and
  without an open page. Sessions live in memory: after a restart, open the new link.

## The page

![The console with a request from the browser chat waiting: header, approvals, devices.](img/console-overview.png)

**Header.** The lab's name; a banner that says `SIMULATED - no real hardware`, `REAL HARDWARE`, or
`REAL HARDWARE (some devices simulated)`; the connection state (`live`, `connecting...`,
`reconnecting`, `not connected`, `signed out`); a button `1 request waiting for you` while something waits (it jumps
to the request); your name and **Sign out**; and the **EMERGENCY STOP** button. The browser tab's
title shows the number of waiting requests, and starts with `STOPPED - ` while the emergency stop
is engaged.

**Notices.** Below the header, the lab's own warnings, and the error notices of any browser chat -
for example that the lab reported an instrument may not be in its safe state. A chat's notices
show whether or not that chat is open, and stay until dismissed (the page keeps the last 8).

**Waiting for your decision.** One card per request that waits for a person (see
[Approving](#approving)). "Nothing is waiting for your decision." when there is none.

**Chat.** The browser chat (see [The chat](#the-chat)).

**Devices.** Every device with its name and id, its state (`ready`, `busy`, `error`, ...), whether
it is simulated, and its capabilities. **Details** opens the device's commands and properties and
reads the properties every 2 seconds while it is open. **Stop** stops that device at once and
cancels its jobs; no confirmation is asked. When the device has accepted the stop, it says so:
"Accepted the stop at HH:MM. Parts that were moving may still be coming to rest: read the device's
state before anyone reaches in."

**Activity.** The jobs - active ones first, then finished ones, up to 30 - each with who asked, how
(`via web-chat`, `via mcp`, ...), its state, progress, error, and a **Cancel** button while it can
be cancelled. Below them the newest 30 records of the audit log, newest last.

Everything the page shows that came from a device, a driver, a model or a configuration file -
names, messages, results - is shown as plain text, never as markup.

## Approving

![An approval card: the request, its parameters with units and allowed ranges, three checks to tick, Deny and Approve.](img/console-approval-card.png)

A card shows what labmux validated, not what a model wrote about it: who asks and through which
front end (`model:scripted-demo via web-chat`), whether the device is simulated, the driver's
maturity, the exact call with every parameter, unit and allowed range (a parameter that is an
alternative to one that was given, such as `speed_rpm` next to `rcf_xg`, shows no range), the
reasons for the risk, and the points the instrument's capability asks you to verify in person.
A parameter given as text is shown quoted, so that `"120"` (text) does not read like `120` (a
number); anywhere on the card, characters that would act on the display (a right-to-left override)
are written as escapes such as `\u202e`. Lines a driver supplies are marked "The instrument says
(the driver's words, not labmux's)", and for a protocol each step that needs approval says when it
can start after your approval. The request id, its digest (a new one for every request, even with
identical content), its job and a countdown (`expires in 4:59`) are at the bottom.

* **Approve** is available once every check is ticked; until then the card says how many are left
  ("Approve is available once every check is ticked (3 left).").
* **Approve** also rests for 0.7 seconds after a card appears or moves on the page ("This request
  has just appeared or moved on the page: Approve is available in a moment. Check that it is the
  one you mean."), so that a click meant for one request cannot land on another that has just slid
  under the pointer.
* A request of risk `high` cannot be approved earlier than 1.5 seconds after the card was first
  shown to your session, so that it is not approved unread.
* **Deny** needs none of this. The optional comment is recorded with your decision.
* A request nobody answers expires (after `approval_timeout_s`, 300 seconds by default), and
  nothing runs.
* There is no "approve all".

After a decision the card says, for a short while, what happened, for example "Approved by pat via
console. The lab runs it now." or "Denied by pat via console. Nothing was run." The first answer
counts, wherever it was given: if the terminal chat or an MCP client's dialog answered first, the
card names that approver and channel (`via terminal`, `via mcp`). Other endings say so as well
("Expired: nobody decided in time. Nothing was run.", "Withdrawn: the request was cancelled (by its
requester, a stop or the emergency stop). Nothing was run.").

Requests from every front end end up here: the browser chat's always, an MCP client's when the
client cannot ask its user or the risk is above what a client may approve
([mcp.md](mcp.md#approvals)), the terminal chat's in addition to its own prompt.

**The console must be open to be asked.** A request that has only the console to ask waits for it
only while a signed-in console page is open (or was, within the last 10 seconds: a reload is not an
operator leaving). With no page open, such a request is refused at once with `approval_unavailable`
instead of waiting for nobody. Requests already waiting when the last page closes stay waiting until
they are answered or expire. The audit log records `console.attached` and `console.detached`.

## Stopping and resetting

**EMERGENCY STOP** (click, tap, Enter on the focused button, or Ctrl+Shift+S anywhere on the page)
engages the lab's emergency stop with no confirmation step and is never disabled. Every job is
cancelled and every device is told to stop. The panel under the header then shows who engaged it,
when and why, and each device's answer:

![The emergency stop panel: every device accepted the stop, the lab's reminder that moving parts may still be coming to rest, and the Reset button.](img/console-estop.png)

Each device that accepted the stop is listed as `accepted the stop`, and below them the lab says
that parts that were moving may still be coming to rest and that each device's properties should
be read before anyone reaches in: accepting a stop is not the same as being at rest. A device that
did not confirm its safe state is listed as such, with the lab's words; check that instrument by
hand. It is a software stop, as the text under the button says: it does not replace
the hardware emergency stop of an instrument ([SAFETY.md](../SAFETY.md)).

The stop stays engaged - also across restarts of labmux - until a person resets it. **Reset...**
opens a form: what was wrong and why it is safe to continue (1 to 500 characters, recorded with
your name), and a box to tick, "I have checked the instruments and it is safe to let the lab act
again". **Reset the emergency stop** then releases it. Resetting resumes nothing: cancelled jobs
stay cancelled. The same can be done with `labmux estop reset --note ...` at a terminal, which
goes through the running console, or with `/reset` in the terminal chat.

**A lab that started while the stop was engaged** (restored from the state directory, or engaged
with `labmux estop engage` while no labmux process ran) has connected none of its devices:
connecting initialises an instrument, and that can make it move. The device list shows each as
`disconnected: not connected: the emergency stop is engaged - resetting the emergency stop
connects it`, and nothing can be read from them. Where the panel would show the devices' stop
results it says "No device was stopped by this process: the emergency stop was already engaged
when the lab started, so labmux connected none of its devices and has sent them nothing." Next to
**Reset...** it lists them: "Not connected while the stop is engaged: balance, centrifuge, ...
Resetting connects them, and connecting initialises an instrument - for some that makes it move.
What each driver declares its connecting does:", then one line per device, "<id> -
<connect_effects>" or "<id> - its driver declares no effect of connecting (it may still initialise
the instrument)". The reset does connect them; afterwards the panel says which were connected
("Connected: ...") and which could not be ("... could not be connected: ... - fix it, then restart
labmux, which connects it (the console has no reconnect of a single device)."). Look at the
instruments, and keep hands out of robots, before you reset.

## When the connection drops

The page learns what happens in the lab from one event stream. When that stream ends, the page
says so, dims what it shows and tries again after 1 second, then after 2, 4, 8 and at most every
10 seconds:

![The header while the server cannot be reached: "reconnecting", and a banner that the page is not showing current state.](img/console-reconnecting.png)

* The lab is not affected: jobs go on, and nothing is stopped because a page lost its connection.
* While the page is disconnected it is not showing the current state; it says so in the banner.
* The EMERGENCY STOP button still sends its request. If the request cannot reach labmux, the page
  says so in capitals instead of pretending:

```text
THE LAB MAY NOT HAVE BEEN STOPPED: The console server could not be reached. The lab keeps running. Check that labmux is still running on this computer. Use the hardware emergency stop.
```

* When the stream is back, the page fetches everything again, including an emergency stop that was
  engaged meanwhile.
* If the session has ended (a restart of labmux, sign-out, 12 hours), the page goes back to
  sign-in.
* While no page is connected, the console stops counting as open after 10 seconds (see
  [Approving](#approving)), and after 30 seconds the browser chat interrupts its running turns.

When the process that hosts the console ends (Ctrl-C in `labmux serve`), the page cannot reach it
any more and shows the banner above. In the terminal, `labmux serve` lists the jobs that are still
active and asks whether to stop all devices; closing the lab cancels jobs but stops no device.

## The chat

The **Chat** panel is the browser chat: a conversation with the same model settings as
`labmux chat`, held by the server (a reload shows the same conversation). Type a message and press
Enter (Shift+Enter starts a new line). **New chat** starts another conversation, **Close this
chat** ends one, and **Stop the model** interrupts a turn; jobs it started keep running. What the
model asks for that needs a decision appears as a card under "Waiting for your decision", never in
the chat itself, and the chat shows a button that takes you to it. Tool calls that the conversation
itself did not carry out (`skipped`, `limit_reached`, `interrupted`, `not_run`, ...) are shown as
not run. Limits and what is recorded are in [chat.md](chat.md#the-browser-chat). Without a model
(`labmux serve --no-chat`, `labmux mcp --console`) the panel says why there is none and what can
be done about it - for `--no-chat`, "Start 'labmux serve' again without --no-chat." - and that an
MCP client can operate the lab instead.

## Saved automations

A protocol that has finished can be kept under a name and used again. Every finished protocol job
(under Activity, and under the tool call in the chat) has a **Save** button: it asks for a name
(lower-case letters, digits, `-` and `_`, starting with a letter or a digit, at most 63
characters; the protocol's own name is suggested) and an optional description, and writes
`automations/<name>.yaml` next to `lab.yaml`. A name that is taken is not overwritten unless you
press **Replace it**. A lab started without a configuration file (built in Python) has nowhere to
keep them, and the panel and the Save buttons do not appear.

The **Saved automations** panel lists them with their description, number of steps, devices and
when and by whom they were saved:

* **Run again** sends the chat a message - `Run the saved automation "<name>" again: validate it
  with a dry run, show me the plan, then run it.` - followed by the saved steps.
* **Modify** puts `Change the saved automation "<name>": ` into the message box and attaches the
  steps (the chip "attached: <name>, N steps" shows it; its x takes them off). Say what to change
  and send: the steps go after your words.
* **Delete** asks first, then removes the file.

Nothing runs from a saved file by itself, and the page never runs a protocol: the model reads the
steps and submits them (or a changed version) with `run_protocol`, so every check, every limit
and every approval applies exactly as for any other request. In the chat, a message that carries
saved steps shows your sentence and the steps folded away under "saved steps (N)". Without a model
Run again and Modify are off, and the panel says why. In the terminal chat the same files are
used through `/save` and `/load` ([chat.md](chat.md)).

## For programs

Everything the page does is a JSON API under `/api/` on the same address, which programs can use
with `Authorization: Bearer <operator token>` and, optionally, `X-Labmux-Operator: <name>` (the
name recorded for decisions; default `operator`). `labmux estop` uses it to reach a running lab.
The reference, endpoint by endpoint, is the docstring of `src/labmux/web/app.py`. The token is
the part of the sign-in link after `#token=`, or the `token` field of `console.json` in the lab's
state directory. For example, a waiting request can be approved like this:

```bash
curl -s -X POST http://127.0.0.1:8765/api/approvals/apr-512e97ac -H "Authorization: Bearer $OPERATOR_TOKEN" -H "X-Labmux-Operator: pat" -H 'Content-Type: application/json' -d '{"approved": true, "confirmed_checks": []}'
```

```text
{"approval_id":"apr-512e97ac","outcome":"approved","approver":"pat","channel":"console","job_id":"job-b58da69d"}
```

`confirmed_checks` must repeat every point to verify, word for word; the rules for high risk and
digests are those of the page. Whoever holds the operator token can approve anything, which is why
it must not be readable by an AI agent ([deployment.md](deployment.md)).

A few points of the API that matter for safety:

* Every change needs `Content-Type: application/json` and a body of at most 64 KiB - except the two
  requests to stop, `POST /api/estop` and `POST /api/devices/{id}/stop`. They are carried out
  whatever their body: its content type, size and form are not judged, and a `reason` is taken
  from it only if it is a JSON object of at most 64 KiB. Host, origin and authentication are
  checked for them as for everything else.
* A device's state (`GET /api/status`, `GET /api/lab`) may carry `"connection": "not connected:
  the emergency stop is engaged"`: the lab did not connect it, and resetting the stop will. Then
  `emergency_stop` carries `"engaged_before_start": true` (this process carried out no stop for
  it) and `held_back`, `{device id: connect_effects or null}` - what the reset will connect, and
  what each driver declares its connecting does. Show it before anyone resets.
* `POST /api/estop/reset` returns `devices`: for each device the reset connected, `null`, or the
  error of one that could not be connected.
* `GET /api/session` says under `chat` whether the browser chat is available, why not, and in
  `remedies` what to do about it. A `429` from `POST /api/session` always means a wrong token.
* The event stream `GET /api/events` ends when its session ends (sign-out, 12 hours idle) or when
  the lab closes (`lab.stopped`); reconnecting after a session ended answers `401`.
* A value nested more than 48 levels deep, in any response or event, arrives as the text
  `(nested too deeply to be shown)`.

The console and its API need Starlette and uvicorn; the `[all]` install includes them, and on
their own, in a checkout of this repository:

```bash
pip install '.[web]'
```
