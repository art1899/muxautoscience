# Security policy

labmux turns requests from programs - including language models - into actions on laboratory
instruments. A security flaw here can become a physical one, so reports are taken seriously and handled
privately.

This page is about *vulnerabilities*: ways to get labmux to do something its design says it must not.
For the safety model itself - what labmux checks, what it cannot check, and what remains the
responsibility of the lab - read [SAFETY.md](SAFETY.md).

## Reporting a vulnerability

Please do **not** open a public issue. Report privately through the repository's
"Report a vulnerability" form (GitHub: *Security* tab -> *Advisories* -> *Report a vulnerability*),
where the repository's host offers one.

The project has no contact address yet: the maintainers must fill in their contact for security
reports here before the first public release.

Please include: the version or commit, how you ran labmux (stdio MCP server, `labmux serve`, chat),
what an attacker needs (which credentials or position), what they gain, and steps or a script that
reproduce it. Simulated devices are enough for a reproduction.

This is a volunteer project without a guaranteed response time. The intent is to acknowledge a report
within a week, to agree on a disclosure date with the reporter, and to credit reporters who want credit.

## Supported versions

Fixes are made on the latest released version. The project is in its 0.x phase: there are no
long-term-support branches.

## What counts

Anything that defeats one of the properties labmux claims, for example:

* an action reaching an instrument without the human approval that the lab's policy requires for it,
  or after the approval was denied, expired or given for different parameters;
* anything callable by a model (a tool argument, a tool call sequence, text placed in a device name,
  protocol name or chat message) that approves a request, resets the emergency stop, lowers a risk
  level, widens a limit or switches a device between simulated and real;
* a command running while the emergency stop is latched, or the latch being cleared without an
  operator;
* limits, interlocks or rate limits being bypassed;
* the operator console or its API being usable without the operator token - including through a web
  page open in the operator's browser (cross-site request forgery, DNS rebinding, cross-site scripting,
  clickjacking);
* an operator token appearing anywhere a model or another user can read it (tool results, events,
  logs, the audit log, error messages, process arguments);
* a parameter value that smuggles additional instrument commands onto the wire through a shipped
  driver or the declarative driver loader;
* a declarative (YAML) driver file causing code execution, file access or network access when loaded;
* audit records being altered, removed or forged without `labmux audit verify` noticing, within the
  limits described in SAFETY.md;
* a crash or hang, triggerable by a model or an instrument reply, that leaves an instrument running
  without a way to stop it.

## What is out of scope

These are properties of the deployment that labmux documents but cannot enforce:

* **Software running under the operator's own OS account.** A program that can read the operator's
  files or terminal - including an AI coding agent that has a shell on the same account - can read the
  operator token, edit the lab configuration or open the serial ports directly. SAFETY.md explains how
  to deploy labmux so that the model's host does not share an account with the operator.
* **Plugins and Python drivers the operator installed.** They are code and run with labmux's
  privileges. Installing one means trusting its author.
* **The lab configuration file.** It is trusted input (it names code to load and contains the standing
  approvals).
* **Physical access** to the instruments or the computer, and instruments that accept commands from
  anyone on their network.
* **What a model says** in a conversation, as opposed to what labmux lets it do.
* **The sign-in link handed to the browser.** `labmux serve --open` and `labmux console` (without
  `--print`) pass the console's sign-in link, operator token included, to the system's browser
  launcher by design; while the launcher runs, other accounts on the computer can see it in the
  process list. On a computer with several accounts, use `labmux console --print` and paste the
  link. Any other way for the operator token to reach process arguments counts.
* **What labmux documents as not implemented** in [SAFETY.md](SAFETY.md#what-is-not-implemented):
  among them TLS (the console and the MCP endpoint speak plain HTTP), a token per MCP client (all
  clients share one and name themselves), and protection of the audit log beyond its hash chain.

## Hardening checklist for operators

See [docs/deployment.md](docs/deployment.md), and "Deploying for real hardware" in
[SAFETY.md](SAFETY.md) for the summary. In short: run labmux under its own OS account, keep the
console on the loopback interface, give MCP clients only the client token, pin instrument
identities in the configuration, and keep the audit log's anchors somewhere that account cannot
rewrite.
