# The MCP server

MCP (the Model Context Protocol) is how AI applications such as Claude Code and Claude Desktop use
tools that another program offers. labmux is such a program: it offers a lab to an MCP client as
eleven tools, and every call goes through the lab's safety pipeline. The model belongs to the
client, so labmux needs no model credentials here.

This page is the reference: what the server offers, the two ways to run it, client set-up, how
approvals work for each kind of client, and the two tokens. The short version for the demo bench is
in [quickstart.md](quickstart.md#way-three-an-mcp-client). The code is `src/labmux/mcp_server.py`.

Everything below was run against the simulated demo bench (`labmux init`) with the MCP Python SDK
2.3.0 as the client, and the client set-up against Claude Code 2.1.337. No real instrument was
involved.

## What a client gets

**Tools.** The same eleven tools the built-in chat uses, with the same names, descriptions and
input schemas (they come from `labmux.tools.Toolset`; what each does is in
[concepts.md](concepts.md) and the exact contract in [specification.md](specification.md)). Each
tool carries MCP annotations, which clients use to decide how careful to be. As listed by
[`examples/mcp/check_client.py`](../examples/mcp/check_client.py):

```text
tools (11):
  list_devices     read-only, idempotent
  describe_device  read-only, idempotent
  read_properties  read-only, idempotent
  execute_command  destructive
  run_protocol     destructive
  get_job          read-only, idempotent
  cancel_job       destructive, idempotent
  get_lab_status   read-only, idempotent
  wait             read-only
  stop_device      destructive, idempotent
  emergency_stop   destructive, idempotent
```

Every tool is also marked `openWorldHint: false`: the lab's devices and nothing beyond them.

**Instructions.** The server's `instructions` (sent when a client connects) are the lab's own
briefing for the model: how to work safely, then the lab's description, then every device with its
capabilities and the operator's notes from `lab.yaml`. For the demo bench it is about 6,600
characters and begins:

```text
You operate laboratory equipment in 'Demo bench' through labmux, on behalf of the people working there. The equipment is real: a wrong command can ruin an experiment, damage an instrument or hurt someone, so accuracy matters more than speed.
...
Devices:
- liquid_handler - Liquid handler [SIMULATED]: liquid_handling. Operator's note: Pipetting robot on the left bench, ...
```

Whether and how a client shows these instructions to its model is the client's decision.

**Results.** A tool result is one JSON text block plus the same data as `structuredContent`.
When the lab says that an instrument did not confirm its safe state, a second text block follows
that starts with `AN INSTRUMENT MAY NOT BE IN ITS SAFE STATE. A person must check it now.`, so
that it is not lost inside a JSON object. How prominently a client shows it is up to the client.
A call that fails inside labmux in an unplanned way returns `internal_error` ("whether anything was
started is not known") and nothing internal.

**Progress.** While a call waits for a job, the job's progress is sent as MCP progress
notifications if the client asked for them.

**Who is recorded.** Every call reaches the lab as actor `mcp:<client name>` (the name the client
gives for itself, cut to 40 letters, digits, `.`, `_` and `-`), source `mcp`. `labmux mcp --actor
NAME` replaces the `mcp` prefix. The MCP Python SDK calls itself `mcp`, so its calls appear as
`mcp:mcp`. Nothing checks that name: every client of one `labmux serve --mcp` uses the same client
token, and a client can call itself whatever it likes - also the name of another client.

## Two ways to run it

| | `labmux mcp` | `labmux serve --mcp` |
|---|---|---|
| Transport | stdio: the client starts labmux and talks over stdin/stdout | Streamable HTTP at `http://127.0.0.1:8765/mcp` |
| Who starts it | the client, for as long as it is connected | you, once; clients connect to it |
| Clients | exactly one | any number, each with the client token |
| Operator console | only with `--console [PORT]` | always, in the same process |
| Authentication | none needed (the client owns the process) | `Authorization: Bearer <client token>` |

One process operates a lab at a time. While `labmux serve` runs a lab, `labmux mcp` for the same
`lab.yaml` refuses to start and says where the running console is:

```text
error: this lab is already being operated by another labmux process (pid 10382; lock file /tmp/.../demo/.labmux/lab.lock)
hint: That process hosts the operator console at http://127.0.0.1:8793/ - 'labmux console' opens it (and 'labmux estop' reaches it). MCP clients connect to its /mcp endpoint if it was started with 'labmux serve --mcp'.
```

### stdio: `labmux mcp`

```bash
labmux mcp -c /path/to/my-lab/lab.yaml --console
```

stdout carries the protocol and nothing else; labmux writes its messages to stderr, which most
clients put into their own log. With `--console` the same process hosts the operator console on
`127.0.0.1:8765` (or `--console PORT`), and stderr gets the sign-in link:

```text
Operator console: http://127.0.0.1:8794/#token=...
  This link signs you in; it is shown only here. 'labmux console' opens it again.
```

Since that link ends up in the client's log, open the console from a terminal instead; it reads the
link from the lab's state directory:

```bash
labmux console -c /path/to/my-lab/lab.yaml
```

`--console` takes a fixed port. If another program (for example a `labmux serve` for another lab)
already listens there, `labmux mcp` exits at once, and the client reports only that the
connection closed. Its log shows:

```text
error: the console cannot listen on 127.0.0.1:8765: Address already in use
hint: Another program is using the port - perhaps another labmux for another lab. Choose another port, or stop that program.
```

`labmux mcp --console` listens on this computer only; with `server.host` set to anything else in
`lab.yaml` it refuses and points to `labmux serve --mcp --allow-remote`.

When the client disconnects, labmux closes the lab: unfinished jobs are cancelled, and no device
is stopped. If jobs were still active, they and the devices that may still be running are listed
on stderr.

### HTTP: `labmux serve --mcp`

```bash
labmux serve --mcp --no-chat
```

```text
labmux serve - lab "Demo bench" - SIMULATED - no real hardware - 11 device(s)
Operator console: http://127.0.0.1:8765/#token=...
  This link signs you in; it is shown only here. 'labmux console' opens it again.
MCP endpoint: http://127.0.0.1:8765/mcp
  Client token: in /path/to/my-lab/.labmux/mcp-client-token (--rotate-client-token replaces it).
  Client configuration (check the exact syntax in your client's documentation):
  {"mcpServers": {"labmux": {"type": "http", "url": "http://127.0.0.1:8765/mcp", "headers": {"Authorization": "Bearer <the contents of the client token file>"}}}}
Press Ctrl-C to stop serving.
```

(`--no-chat` leaves out the browser chat, which an MCP set-up does not need; see
[chat.md](chat.md).) All of this goes to stderr. The printed client configuration is the format
Claude Code uses (checked below); for Claude Desktop use stdio.

What the endpoint checks, in this order:

* **Token.** Without `Authorization: Bearer <client token>` the answer is `401` with no body.
* **Host.** The endpoint answers only to the names `127.0.0.1`, `localhost` and `[::1]` (any
  port); any other `Host` header gets `421`. This stops a web page from reaching the endpoint
  through your browser by DNS rebinding.
* **Origin.** A request that carries an `Origin` header is refused with `403`. Programs send none;
  browsers always do, and no web page has business here.

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:8765/mcp -H 'Content-Type: application/json' -d '{}'
```

```text
401
```

Run one process: sessions, pending questions and the instruments all live in it.

**On a network.** `labmux serve` listens on `127.0.0.1` unless you pass `--host` and
`--allow-remote`. Then the endpoint also answers to that host name and to each `--allowed-host
NAME`, and labmux prints a warning that it provides no TLS: the client token crosses the network in
clear text. Prefer an SSH tunnel, as [deployment.md](deployment.md#the-console-from-another-computer)
describes, together with a separate account and who gets which token. A TLS-terminating proxy works
for `/mcp` only if it passes requests on with `Host: 127.0.0.1:PORT` and no `Origin` header; the
console page is refused behind such a proxy. Results that wait for the console carry its address as
people open it: with `--host 0.0.0.0`, the first `--allowed-host` (else this computer's name), and
with `--port 0` the port actually chosen.

## Setting up a client

The client starts `labmux` from a directory of its own choosing, so use full paths: the `labmux`
program inside your virtual environment (`command -v labmux` prints it while the environment is
active) and your `lab.yaml`. Ready-made files are in [`examples/mcp/`](../examples/mcp/README.md).

### Claude Code

Checked against Claude Code 2.1.337 and its documentation
([Connect Claude Code to tools via MCP](https://code.claude.com/docs/en/mcp)). Claude Code's own
options go before the server name; everything after `--` is the command it runs:

```bash
claude mcp add labmux -- /path/to/.venv/bin/labmux mcp -c /path/to/my-lab/lab.yaml --console
```

```bash
claude mcp list
```

```text
Checking MCP server health...

labmux: /path/to/.venv/bin/labmux mcp -c /path/to/my-lab/lab.yaml --console - Connected
```

(Claude Code prints an ellipsis character and a check mark before `Connected`; they are written in
ASCII here.)

Without `--scope` the entry is private to you in the current project. `--scope project` writes it
to `.mcp.json` in the project directory instead, in the form of
[`claude-code-stdio.mcp.json`](../examples/mcp/claude-code-stdio.mcp.json); `claude mcp list` then
shows it as "Pending approval" until you approve it in an interactive `claude` session.

For `labmux serve --mcp`, add the endpoint with the client token as a header. In the lab's
directory, while `labmux serve --mcp` runs:

```bash
claude mcp add --transport http labmux http://127.0.0.1:8765/mcp --header "Authorization: Bearer $(cat .labmux/mcp-client-token)"
```

This stores the token in Claude Code's configuration (`~/.claude.json`). To keep it out of files,
use [`claude-code-http.mcp.json`](../examples/mcp/claude-code-http.mcp.json) as `.mcp.json`: it
reads the token from the environment variable `LABMUX_MCP_TOKEN` when Claude Code starts. With
the variable unset, Claude Code warns `Missing environment variables: LABMUX_MCP_TOKEN` and the
connection fails with HTTP 401.

### Claude Desktop

Claude Desktop starts local MCP servers that are listed in its file `claude_desktop_config.json`,
in the form Claude Code's documentation (the page linked above, section "Use Claude Code as an MCP
server") shows for that file: `type`, `command`, `args`. For labmux that is
[`claude-desktop.json`](../examples/mcp/claude-desktop.json):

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

This entry was not tried in Claude Desktop for this page (there is none in this environment), and
the page that says where Claude Desktop keeps the file could not be fetched; look it up in Claude
Desktop's own help. Use stdio: nothing in Claude Desktop's documentation that could be opened says
that this file accepts an HTTP entry. Claude Desktop's "custom connectors" are a different
mechanism: according to
[Getting started with custom connectors using remote MCP](https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors-using-remote-mcp),
Claude connects to them from Anthropic's cloud, and the server must be reachable from the public
internet - a labmux on your computer is not, and should not be.

### Any other client, or a check without a model

[`examples/mcp/check_client.py`](../examples/mcp/check_client.py) connects the way a client does
and reads the lab's status once; it changes nothing:

```bash
python examples/mcp/check_client.py stdio /path/to/my-lab/lab.yaml
```

```text
server: labmux 0.1.0
protocol: 2026-07-28
instructions: 6602 characters, beginning: You operate laboratory equipment in 'Demo bench' through lab...
tools (11):
  list_devices     read-only, idempotent
...
lab: Demo bench; emergency stop engaged: False; devices: 11
```

```bash
python examples/mcp/check_client.py http http://127.0.0.1:8765/mcp /path/to/my-lab/.labmux/mcp-client-token
```

## Approvals

Some requests need a person's yes before they run: those at or above `safety.confirm_at`
(`moderate` by default; see [configuration.md](configuration.md)). An MCP client is a program
labmux does not control, so labmux cannot know whether a person really answered a dialog the client
showed. Three rules follow from that.

1. **A client's dialog may approve only up to `client_approval_max_risk`** (default `moderate`).
   Every approval that comes through MCP is recorded as approved by `user of <client name> (via
   MCP)`, channel `mcp`. A request above that risk is never put to the client: it waits for the
   operator console, or, if no console page is open, is refused at once.
2. **No tool argument means "confirmed".** The model writes tool arguments, so nothing a tool call
   contains can answer for a person.
3. **Silence is a no.** A request nobody answers expires after `approval_timeout_s` (300 s by
   default) and nothing runs.

Claude Code, for example, can answer dialogs without showing them to anyone (its documentation
describes an `Elicitation` hook that does this). That is why rule 1 exists. The steady way to
approve is the operator console.

### What happens to a request that needs approval

What labmux does depends on what the client declared when it connected:

| The client | The request is at or below `client_approval_max_risk` | The request is above it |
|---|---|---|
| can show a form (MCP *elicitation*, form mode) | the client shows labmux's question; an open console can answer too, and the first answer counts | console only |
| cannot show a form | console only | console only |

"Console only" means: if a signed-in console page is open, the request appears in its approvals
panel and the tool result says where the console is; if no console page is open, the request is
refused at once with `approval_unavailable`. A console counts as open while a signed-in page has
its event stream open, and for 10 seconds after it closes (a reload is not an operator leaving).
See [operator-console.md](operator-console.md#approving).

**The question.** A client that can show forms is sent the request as labmux rendered it, with a
form of two fields: `approve` (a checkbox, unticked by default) and an optional `comment` of up to
200 characters for the audit log. From the demo bench:

```text
mcp:mcp (via mcp) asks to run on SIMULATED devices only:
  heater_shaker.set_temperature(temperature_c=65.0 degC)  risk: MODERATE [SIMULATED]
    what:   Set the target temperature and start regulating towards it.
    why:    moderate risk; hot enough to burn skin (above 60 degC); the plate adapter can scald above 60 degC
    limits: temperature_c 30 to 70 degC
Request apr-16373b57, digest 8080e736. Unanswered requests are refused.
```

Only a submitted form whose `approve` is `true` approves. Declining, closing the dialog or
submitting it unticked refuses; the tool result then says:

```text
{"job_id":"job-c110304f","kind":"command","status":"denied",...,"error":{"code":"approval_denied","message":"user of mcp (via MCP) declined heater_shaker.set_temperature","retryable":false,"hint":"Do not retry the same request. Ask the operator how they want to proceed.",...}}
```

An answer labmux cannot read counts as no answer: the request waits for the console if one is
open, and is refused if not.

**No console open, no form.** The same request from a client that cannot show forms, with no
console page open:

```text
{"job_id":"job-dad8cd01","kind":"command","status":"denied",...,"error":{"code":"approval_unavailable","message":"heater_shaker.set_temperature needs human approval (risk: moderate), but no approval channel is attached","retryable":false,"hint":"Ask the operator to run the labmux console, to use an interactive chat, or to add a standing approval for this command to the lab's safety policy. Do not retry until then."},"started":false,...}
```

**Above the client's limit.** With `client_approval_max_risk: low` in the `safety:` section, the
same moderate request from a client that can show forms is not put to it:

```text
{"job_id":"job-cebbfdf4",...,"status":"denied",...,"error":{"code":"approval_unavailable","message":"heater_shaker.set_temperature needs approval at risk level moderate, which this lab accepts only from its own operator console, not from a dialog in the client program (limit for those: low); no console is attached","retryable":false,"hint":"Ask the operator to open the labmux console (labmux serve) and approve it there. Do not retry until then."},...}
```

**Waiting for the console.** With a console page open, the call returns after its wait (`wait_s`,
20 s by default, at most 50 s) with the job still pending, the console's address, and what the
model should do next:

```text
{"job_id":"job-09bb7c50","kind":"command","status":"pending_approval","finished":false,...,"approval_id":"apr-4cec98ef","cancellable":true,"waiting_s":100.1,"next":"Waiting for a human to approve this in the console. You cannot approve it. Tell the user it is waiting, then call get_job (with wait_s) to learn the outcome.","console_url":"http://127.0.0.1:8779/"}
```

A job that has not started has `waiting_s` (how long it has waited) instead of `elapsed_s`. In a
sped-up simulated lab the tools count in lab time: the demo bench runs 100 times faster, so the
`100.1` above is one second.

The job stays in the lab. When the operator decides, `get_job` reports the outcome.

### Protocol versions

The server speaks both MCP eras that the SDK serves, and a client gets the same behaviour on
either:

* **Up to 2025-11-25** (the handshake era) the server may ask the client in the middle of a call:
  labmux sends `elicitation/create` and the call waits for the answer.
* **From 2026-07-28** it may not. The call returns the question instead of a result
  (`InputRequiredResult`), with a sealed note of which approval and which job it concerns; the
  client calls again with the answer, and labmux reports the job. Nothing runs twice for this: the
  job waited in the lab, and the second call can only read it. A declined, dismissed, late,
  replayed or altered answer runs nothing. The seal's key exists only in memory, so a question does
  not survive a restart of labmux - and neither does the pending approval.

Over HTTP on 2026-07-28 there are no sessions, so all callers of one `labmux serve --mcp` count as
one session. Per-session safety rules (the refusal for 60 s after a decline, the duplicate check,
per-session rate limits) then apply to all of them together.

### When a client goes away

Jobs belong to the lab, not to the call. A client that abandons a call or disconnects leaves its
jobs running, and a stop it asked for is carried out. What ends with the call is the client's
chance to approve: its open question is withdrawn, and the request waits for the console or is
refused.

## The two tokens

`labmux serve --mcp` uses two different tokens, and neither opens the other's door:

| | Operator token | Client token |
|---|---|---|
| For | the person at the operator console | the MCP client program |
| Allows | everything the console does: approving, stopping, resetting the emergency stop | the eleven tools, and approvals only within rule 1 above |
| Where it is | in the sign-in link on stderr, and in `<state dir>/console.json` (file mode 0600) while the process runs | `<state dir>/mcp-client-token` (file mode 0600) |
| Lifetime | new at every start | kept across restarts; `--rotate-client-token` replaces it |

The state directory is `.labmux` next to `lab.yaml` unless the configuration says otherwise; with
`--simulate` it is `.labmux/simulated`, so a simulated run has its own client token. Checked
against a running server:

```text
client token on /api/status: 401
operator token on /mcp: 401
operator token on /api/status: 200
```

Give the client token to the MCP client, and the operator token to nobody but the operator. An AI
agent that can read the operator's files (a coding agent with a shell, running under the
operator's account) can read both, and with the operator token it can approve its own requests.
[deployment.md](deployment.md) explains how to run labmux under its own account so that this
cannot happen.

## From Python

`labmux.mcp_server` offers the same server to your own program: `run_stdio(toolset, ...)` serves
one client on stdin/stdout, `http_app(toolset, token=...)` returns an ASGI application, and
`build_server(toolset, ...)` the bare `mcp.server.Server`. Two of their options are set by the
command line for you, or not at all: `console_url` (the address put into results that wait for the
console; a string, or a function that returns it, or `None` while it is not known yet) and `confirm_timeout_s` (how long a client's dialog may stay open; by default as long as
`approval_timeout_s`, and the command line has no option for it). The
docstrings in `src/labmux/mcp_server.py` are the reference. The MCP SDK is optional; the `[all]`
install of [quickstart.md](quickstart.md) includes it, and on its own, in a checkout of this
repository:

```bash
pip install '.[mcp]'
```
