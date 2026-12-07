# Deploying labmux next to real hardware

This page is for whoever installs labmux on the computer that is cabled to the instruments. Read
[SAFETY.md](../SAFETY.md) first: it says what labmux checks and what it cannot. This page says how to
run it so that those checks mean something: an operating-system account of its own, file
permissions, the two tokens, the console from another computer, pinned instrument identities,
audit anchors, running it as a service, backups, and a checklist for the first real run.

The commands are for Linux with systemd (written on Ubuntu 24.04). The commands that create
accounts and change groups were run only against a copy of the account files
(`useradd --prefix`, `usermod --prefix`), not on a live system; check them against your
distribution's documentation. On Windows and macOS the principles are the same; this page has no
recipe for them.

## Why labmux needs an account of its own

Approvals mean something only if the thing that asks cannot also answer. Under the account that
runs labmux, these decide that:

* the **operator token**, which approves anything, stops and resets: it is in the sign-in link
  that the running process prints, and in `<state_dir>/console.json` while the process runs;
* the **terminal prompts** of `labmux chat`, `labmux call` and `labmux estop reset`;
* the **lab configuration**, which is trusted input: it names Python code to load, holds the
  standing approvals, the limits and `confirm_at`;
* the **state directory**: the emergency-stop latch and the audit log;
* the **instruments themselves**: serial ports that the account may open, network instruments it
  can reach.

An AI agent that has a shell under that account - a coding agent such as Claude Code with shell
access, or any program it starts - can therefore do everything the operator can: read
`console.json` and approve its own requests through the console's API; run `labmux call` or
`labmux estop reset` inside a pseudo-terminal (as `script` or `expect` do) and type the answer
itself, which labmux cannot tell from a person typing (checked with `labmux call`); edit the
configuration; open `/dev/ttyUSB0` and talk to the instrument without labmux; delete the latch file
and the audit log together. None of labmux's checks hold against that.

So, with real hazardous hardware connected, keep three kinds of account apart:

```text
labmux             runs "labmux serve --mcp"; owns /srv/labmux (lab.yaml, state directory);
                   the only account in group dialout (serial ports)
the operator's     a browser with the console; no AI agent with a shell runs here;
                   not in dialout, cannot read /srv/labmux
the agent's        Claude Code, Claude Desktop or another MCP client - or another computer;
                   has the client token and nothing else; not in dialout, no sudo
```

The AI client reaches the lab only through the MCP endpoint, with the client token. Every command
it asks for goes through the safety pipeline. What needs a person waits for the operator's console,
or, up to `client_approval_max_risk` (default `moderate`), is put to whoever the client program
shows its dialog to (see the end of
[A configuration for real hardware](#a-configuration-for-real-hardware)). An account with `sudo`
rights can become the `labmux` account; give the agent's account none. `id USER` shows an
account's groups: the first account of a fresh installation is often in `sudo`, and on some system
images in `dialout` as well. Do not run an agent there.

## Installing

Install labmux where the `labmux` account can read it but not change it, so that nothing running
under that account can modify the code that checks it. From a checkout of this repository:

```bash
sudo python3 -m venv /opt/labmux/.venv
```

```bash
sudo /opt/labmux/.venv/bin/pip install '/path/to/labmux[all]'
```

`[all]` brings the console, the MCP server, the chat, serial and HTTP transports; a driver page
names any other extra its driver needs ([drivers/index.md](drivers/index.md)).

## The account and its files

```bash
sudo useradd --system --user-group --home-dir /srv/labmux --create-home --shell /usr/sbin/nologin labmux
```

```bash
sudo usermod -aG dialout labmux
```

```bash
sudo chmod 700 /srv/labmux
```

```bash
sudo install -m 600 lab.yaml /srv/labmux/lab.yaml
```

```bash
sudo chown labmux:labmux /srv/labmux/lab.yaml
```

Take the operator's account out of `dialout` (`sudo gpasswd -d alice dialout`, then log in again):
an account that can open the port can bypass labmux. Driver files and plugins the configuration
names are code that runs with labmux's rights: keep them where the `labmux` account can read them
and only whoever administers the lab can change them.

labmux creates the state directory, and any missing directory above it, with mode 700, and the
files in it (latch, audit log, anchors, lock, tokens, `results/` and the results in it) with mode
600, whatever the umask. A directory or file that already exists keeps its mode; if the state
directory can be written by others, the lab says so in a warning when it starts ("The lab's state
directory ... can be written by others ... Make it private: chmod 700 ..."). Check with
`ls -la /srv/labmux/.labmux` that nobody else can write there. The service below also sets
`UMask=0077` for anything else it writes. A command run with `sudo -u labmux` does not get that
umask, which is one more reason to keep `/srv/labmux` itself at mode 700.

Give the state directory room. The audit log grows with every request; when the volume it is on
has less than `safety.min_free_state_mb` (default 32 MB) free, labmux refuses every request but
the stops, so that an emergency stop can still be saved and recorded, and it warns at start when
less than four times that is free. A volume of its own for `/srv/labmux` keeps other programs
from filling it.

## Audit anchors

The audit log (`<state_dir>/audit.jsonl`) is a hash chain: `labmux audit verify` finds a record
that was changed or removed in the middle. Records cut off the end, or a log replaced as a whole,
are found only against *anchors* - the sequence number and hash of the newest record, which labmux
appends to a second file for the first record of a new log (so a log with records always has one),
then every `anchor_every` records counted from the last anchor (default 100), and when the lab
closes. By
default that file is next to the log, where the same account can rewrite both. Put it where the
`labmux` account can append but not rewrite. On Linux file systems that support it (ext4, XFS),
the append-only attribute does that; only root can set or clear it:

```bash
sudo install -d -m 700 -o labmux -g labmux /var/lib/labmux-anchors
```

```bash
sudo install -m 600 -o labmux -g labmux /dev/null /var/lib/labmux-anchors/bench3.anchors.jsonl
```

```bash
sudo chattr +a /var/lib/labmux-anchors/bench3.anchors.jsonl
```

and name the file in `audit.anchor_path`, as the configuration below does. labmux opens the
anchor file for appending only, so it keeps working. Rewriting, truncating, renaming or deleting
the file fails with "Operation not permitted", for root as well, until root clears the attribute
(`chattr -a`). A run with `--simulate` writes its anchors beside it, to
`bench3.anchors.simulated.jsonl`. A lower `anchor_every` leaves fewer records at the end of the
log that could vanish undetected (with 100, up to 99); each anchor is one short line. An anchor
that cannot be written does not stop the lab: labmux logs the failure in one line and shows it as
the lab warning "audit anchors cannot be written to <file>: ..." (in `get_lab_status`, the
console and the chat's `/status`); `--debug` adds the traceback.

Verify regularly, and before every backup, as an account that can read the log:

```bash
sudo -u labmux /opt/labmux/.venv/bin/labmux audit verify -c /srv/labmux/lab.yaml
```

```text
/srv/labmux/.labmux/audit.jsonl: intact - 12 record(s), checked against 2 anchor(s) in /var/lib/labmux-anchors/bench3.anchors.jsonl.
```

Its exit status is 1 when the log is broken, with the place:

```text
audit.jsonl: BROKEN at line 5: record was modified (hash mismatch)
The first 4 record(s) are intact. Keep the file as it is and find out what happened.
```

```text
audit.jsonl: BROKEN: the log ends at record 9, but an anchor proves that record 12 existed: records were removed from the end
The first 9 record(s) are intact. Keep the file as it is and find out what happened.
```

Whoever can cut records off the end of the log can usually delete the anchor file too, so a missing
anchor file is not a pass. For the lab's own log, `labmux audit verify` then answers "NOT VERIFIED:
the chain of the N record(s) present is consistent, but the anchor file is missing (none at ...),
so records removed from the end of the log would not be noticed." and exits with status 1 (with
`--json`: `"ok": false`, and the sentence in `problem`), and the lab says the same in a warning
when it starts (and begins a new anchor file, which can vouch only for records from then on).

What the chain cannot prove is in [SAFETY.md](../SAFETY.md#the-audit-log-and-its-limits).

## A configuration for real hardware

```yaml
# lab.yaml
labmux: 1

lab:
  name: Bench 3
  description: Sample preparation in room 2.14. Real instruments.

audit:
  # An append-only file that the labmux account cannot rewrite (see "Audit anchors").
  anchor_path: /var/lib/labmux-anchors/bench3.anchors.jsonl

safety:
  confirm_at: moderate

devices:
  balance_1:
    driver: mettler.sics_balance
    name: Analytical balance, bench 3
    transport:
      type: serial
      port: /dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K3XYZ-if00-port0
    options:
      capacity_g: 220
      readability_g: 0.0001
    identity:
      serial: "B207696838"

  titrant_pump:
    driver: newera.ne1000
    name: Syringe pump, left
    notes: B-D 60 mL plastic syringe. The outlet goes to the reactor inlet.
    transport:
      type: serial
      port: /dev/serial/by-id/usb-Prolific_Technology_Inc._USB-Serial_Controller-if00-port0
    options:
      syringe_diameter_mm: 26.59
      syringe_volume_ml: 60
    identity:
      model: NE1000
    limits:
      infuse: {flow_rate_ml_min: {max: 5}}
      withdraw: {flow_rate_ml_min: {max: 5}}
```

The state directory is `.labmux` next to the file, here `/srv/labmux/.labmux`. Every key is in
[configuration.md](configuration.md); the safety settings worth reviewing for each instrument
(`limits`, `risks`, `escalations`, `interlocks`, `deny`, `allow`) are summarised in
[SAFETY.md](../SAFETY.md#risk-levels-and-the-default-policy). Check the file as the account that
will run it:

```bash
sudo -u labmux /opt/labmux/.venv/bin/labmux check -c /srv/labmux/lab.yaml
```

```text
lab.yaml: valid. Lab "Bench 3" - REAL HARDWARE - 2 device(s).

mettler.sics_balance (device balance_1): ok
newera.ne1000 (device titrant_pump): ok

All checks passed.
```

`labmux check` connects nothing; it runs each driver's checks against its simulation. A warning
it prints (a catch-all standing approval, `confirm_at: never` with real devices) is something to
understand before going on. A policy entry that matches nothing - a misspelt device or command in
`deny:`, `allow:` or `interlocks:` - is not a warning but an error, and the file is refused.

If the MCP client will run without a person watching it - an agent in a loop, a scheduled job -
or you do not know how it shows its dialogs, add `client_approval_max_risk: never` under
`safety:`. Then no dialog in a client program can approve anything, and every approval waits for
the console or a terminal.

## Pinning instrument identities

USB-to-serial adapters get their names (`/dev/ttyUSB0`, `/dev/ttyUSB1`) in the order they are
found, two units of the same model can be swapped, and a network address can be reused. The names
under `/dev/serial/by-id/` follow the adapter, not the instrument behind it. `identity:` makes
labmux compare what the instrument reports about itself, after connecting, with what the
configuration expects (`*` is a wildcard). If they differ, the device stays out of service: it is
put in its error state, the error names each field that differs, and nothing is sent to it until
an operator has fixed the cabling or the configuration and reconnected it - by restarting labmux,
which connects every device as it starts (no front end reconnects a single device). Simulated
devices are not compared.

`labmux check --connect` connects every device, identifies it and reads its properties once. It
sends no command, but connecting runs each driver's connect sequence, which acts on some
instruments (homing, writing settings; see the end of this section). For real instruments it asks
for confirmation (or `--yes`), and the question lists what the drivers declare in
`connect_effects`: "Connecting also acts on some of them: <id> - <effects>", or "None of their
drivers declares that connecting does more (connect_effects)." - which is a statement about the
drivers, not a guarantee. Run it with the instruments switched on, while the service is not
running (one lab, one process), and copy what it reports into `identity:`. While the emergency
stop is engaged it connects nothing and reports each device as `not connected: the emergency stop
is engaged (reset it to connect)`.

```bash
sudo -u labmux /opt/labmux/.venv/bin/labmux check --connect -c /srv/labmux/lab.yaml
```

The report has this form; the identities below are those of the drivers' emulators, from the
same command with `--simulate`:

```text
...
balance_1 [simulated, mettler.sics_balance]: idle
  identity: {"serial": "0123456789", "model": "LABMUX-EMU", "firmware": "1.00 0.0.0.0.0"}
  ...
titrant_pump [simulated, newera.ne1000]: idle
  identity: {"model": "NE1000", "firmware": "3.923"}
  ...
```

What to pin, per driver: the balance's `serial` (`mettler.sics_balance`), the robot's `serial`
(`opentrons.*`), the server's `server_uuid` (`sila2.device`), the PyLabRobot version
(`pylabrobot.liquid_handler`, [drivers/pylabrobot.md](drivers/pylabrobot.md)). The NE-1000 reports
no serial number, only its `model` and `firmware`: two such pumps cannot be told apart, so keep
their cables labelled and their by-id port names in the configuration.

The comparison runs after the driver's connect sequence. A driver that writes settings while it
connects writes them before the comparison: the NE-1000 driver writes the syringe diameter (where
it differs) and its program to whichever pump answers on the port. The PyLabRobot bridge compares
the pinned version before it initialises the robot - and initialising moves it, also under
`labmux check --connect`.

## The two tokens

| | Operator token | Client token |
|---|---|---|
| Who gets it | the operator | the MCP client program |
| What it allows | everything the console does: approve any request, stop, reset the emergency stop | the eleven tools; approvals only through the client's own dialog and only up to `client_approval_max_risk` |
| Where it is | the sign-in link on the process's stderr; `<state_dir>/console.json` (mode 600) while the process runs | `<state_dir>/mcp-client-token` (mode 600) |
| Lifetime | new at every start | kept across restarts; `labmux serve --mcp --rotate-client-token` replaces it |

Neither token opens the other's door: the client token is refused by the console's API, the
operator token by the MCP endpoint ([mcp.md](mcp.md#the-two-tokens)).

**The operator** gets the sign-in link from the running process, as the `labmux` account, and opens
it in the browser of their own account:

```bash
sudo -u labmux /opt/labmux/.venv/bin/labmux console --print -c /srv/labmux/lab.yaml
```

The link is `http://127.0.0.1:8765/#token=...`; the page removes the token from the address bar
once it has read it. Three things to know:

* On a computer with several accounts, use `--print`. `labmux console` without it, and
  `labmux serve --open`, hand the link - token included - to the system's browser launcher, and
  while the launcher runs its command line is visible to other accounts in the process list.
* The service writes the sign-in link to its standard error, which systemd keeps in the journal.
  Whoever can read the system journal can read the token: on Ubuntu 24.04, root and the members
  of `adm` and `systemd-journal` (the journal directory's group and the access list that
  `/usr/lib/tmpfiles.d/systemd.conf` sets). Keep those groups to the people who may operate the
  lab.
* A token that may have leaked is replaced by restarting the service. Signing out ends that
  session in every tab; a session also ends after 12 hours without a request and without an open
  page.

**The MCP client** gets the contents of the client token file, copied by an administrator into the
client's configuration under the agent's account (how, per client: [mcp.md](mcp.md),
[examples/mcp](../examples/mcp/README.md)):

```bash
sudo cat /srv/labmux/.labmux/mcp-client-token
```

The token is a credential: keep it out of files that are committed or shared, and rotate it when a
copy may have gone astray.

## The console from another computer

`labmux serve` listens on `127.0.0.1` unless it is given another address (`--host ADDRESS`, or
`server.host` in the configuration) together with `--allow-remote`. On a network it has no TLS: both
tokens and everything else cross it in clear text, and labmux prints a warning saying so. Prefer an
SSH tunnel that keeps the same port number, from the computer the operator sits at:

```bash
ssh -L 8765:127.0.0.1:8765 lab-pc
```

Then open the link from `labmux console --print` in a browser on that computer. To the console the
requests look like local ones (`Host: 127.0.0.1:8765`, the same origin), which it accepts. An MCP
client on another computer can use the same kind of tunnel. (The tunnel was not run while this page
was written; the header checks it relies on were.)

A TLS-terminating reverse proxy works for the MCP endpoint only, and only if it passes requests
on with a loopback `Host` (`127.0.0.1`, `localhost` or `[::1]`, with any port, for example
`Host: 127.0.0.1:8765`) and adds no `Origin` header: labmux answers any other host name with 421
and any `Origin` on `/mcp` with 403. The console page does **not** work behind such a proxy today.
The browser sends `Origin: https://...`, which the console refuses as a foreign origin (403
`foreign_origin`) - for every change, the emergency stop included. The option
`--allowed-host NAME` of `labmux serve` does not change that: it adds only `NAME:PORT` (labmux's
own port) as a host, and the only origin the console accepts is `http://` followed by an allowed
host.

## Running it as a service

```ini
[Unit]
Description=labmux: the lab's instruments behind one safety pipeline
After=network-online.target
Wants=network-online.target

[Service]
User=labmux
Group=labmux
UMask=0077
WorkingDirectory=/srv/labmux
ExecStart=/opt/labmux/.venv/bin/labmux serve --mcp --no-chat -c /srv/labmux/lab.yaml
Restart=no

[Install]
WantedBy=multi-user.target
```

Save it as `/etc/systemd/system/labmux.service` (`systemd-analyze verify` accepts it once the paths
in it exist), then:

```bash
sudo systemctl daemon-reload
```

```bash
sudo systemctl start labmux
```

`--no-chat` starts no model inside the service; the AI client connects through MCP. Without it
the console also offers its browser chat, and the `labmux` account then needs credentials for the
model: `ant auth login` run as that account, or `ANTHROPIC_API_KEY` in the service's environment.

**`Restart=no`, and start it by hand.** Starting connects every device, and connecting can move an
instrument: the PyLabRobot bridge initialises the robot, which moves. After a crash, and after a
reboot, a person should look at the bench before labmux connects to it. `systemctl enable` would
start it at every boot; leave it off unless you have checked, for every driver in the
configuration, that connecting only reads (its page under [drivers/](drivers/index.md), its
`connect_effects`, the line "connecting: ..." of `labmux describe DEVICE`, and for a YAML driver its `identify:`
section, say what it sends). The one exception is a start while the emergency stop is engaged: then
labmux connects no device, and the devices are connected when a person resets the stop (see
[SAFETY.md](../SAFETY.md#connecting-and-starting-under-the-stop)).

**Stopping the service is not a stop.** `systemctl stop` sends `SIGTERM`; labmux cancels its jobs
and stops no device, so that an incubator keeps its temperature, and it writes what it left
running to its log. With a timed shake still running on a simulated heater-shaker, `SIGTERM` gave:

```text
Stopping: the console is closed.
1 job(s) are still active:
  job-0093d812  heater_shaker.start_shaking  running
Leaving cancels these jobs but does not stop any device: heater_shaker may still be running.
devices that may still be running: heater_shaker
```

To leave the instruments at rest, engage the emergency stop through the running process first,
then stop the service:

```bash
sudo -u labmux /opt/labmux/.venv/bin/labmux estop engage -c /srv/labmux/lab.yaml service maintenance
```

```bash
sudo systemctl stop labmux
```

The stop is saved, so the next start comes up stopped and connects no instrument: nothing is
initialised, homed or written until a person has looked at the bench and reset the stop (in the
console, or `labmux estop reset --note ...`). That reset then connects the instruments, and
connecting can move them; clear the decks first. Until the reset, the devices cannot be read
either.

**One lab, one process.** While the service runs, a second labmux process on the same
configuration (`labmux call`, `labmux chat`) is refused and told where the running one is.
`labmux console` and `labmux estop` reach the running process through `console.json`. The
service's messages, the sign-in link among them, are in `journalctl -u labmux`.

## Backups of the state directory

The state directory holds the audit log and its anchors (unless they live elsewhere), the
emergency-stop latch (`estop.json`), the lock of the running process (`lab.lock`), the MCP client
token, `console.json` with the operator token while the process runs, `results/` (command results
too large to send to a model) and `simulated/` (the same for runs with `--simulate`).

* Back it up with the service stopped, or verify the copy. A copy taken while a record is being
  written can end in half a line; `labmux audit verify --file COPY` then reports
  "BROKEN at line N: line is not valid JSON" for the last line. Copy the anchor file with it, and
  verify the copy against it with `labmux audit verify --file COPY --anchors COPY_OF_ANCHORS`.
  Without `--anchors` the command looks for `<copy>.anchors.jsonl` beside the copy; if there is
  none it prints "warning: the chain of the N record(s) present is consistent, but the anchor file
  is missing (none at PATH), so records removed from the end of the log would not be noticed." on
  stderr, reports "intact - N record(s), no anchor file (none at PATH; name it with --anchors).",
  exits with status 0 (with `--json`: `"ok": true` and the sentence in `warning`), and cannot see
  records missing from the end. An anchor file named with `--anchors` that does not exist is an error.
* A backup holds the client token, and the operator token if it was taken while labmux ran: store
  it as you store the state directory. After restoring onto another computer, rotate the client
  token.
* A restored log older than the anchors fails verification ("records were removed from the end").
  That is the anchors doing their job: keep the newer log if you have it, and record why.
* Restoring an old `estop.json`, or deleting it, does not release an emergency stop: if the audit
  log shows a stop that was never reset, the lab comes up stopped and says why. Reset it as a
  person, after checking the instruments.

## Pre-flight checklist

Before the first real run, and after every change to the computer, the configuration or the
instruments:

1. `labmux check -c /srv/labmux/lab.yaml`, run as the `labmux` account, passes, and every warning
   it prints is understood.
2. Every driver's "Before you trust this driver" list ([drivers/index.md](drivers/index.md)) has
   been worked through with the instrument on the bench. The two shipped YAML drivers
   (`namur.hotplate_stirrer`, `scpi.power_supply`) have theirs in
   [declarative-drivers.md](declarative-drivers.md#the-shipped-examples); for a YAML driver of your
   own, every line marked `VERIFY` in the driver file.
3. `labmux check --connect` has identified every instrument, and `identity:` pins each one.
4. `limits`, `risks`, `escalations`, `interlocks` and `deny` have been compared with the site's
   risk assessment: everything that can hurt someone in this setup is `high`, including opening
   containment and motion within reach of people.
5. Every standing approval in `safety.allow` names a device and a command, bounds its parameters
   and has an `expires` date.
6. The hardware emergency stops are within reach and the instruments' own interlocks have been
   tested - without labmux.
7. labmux's emergency stop has been tried from the console and from the terminal: every device
   accepted the stop, every instrument really came to rest, and the reset worked - including a
   reset after a restart under the stop, which connects the instruments again.
8. labmux runs under its own account; `/srv/labmux` is mode 700; the operator's and the agent's
   accounts are not in `dialout`, cannot read `/srv/labmux`, and the agent's has no `sudo`.
9. The AI client has only the client token; `client_approval_max_risk` fits how the client is
   used.
10. `labmux estop status` shows the stop released (or engaged on purpose), and
    `labmux audit verify` reports the log intact against anchors that the `labmux` account cannot
    rewrite.
11. The people who approve know what a prompt shows, and that `checked` means they have looked.
