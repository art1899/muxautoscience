# labmux documentation

labmux puts laboratory instruments behind one standard interface that people and AI models can
use, and sends every request through one safety pipeline. This page lists the documentation by what
you want to do. Version 0.1.0, alpha: no driver has been run against its instrument yet.

## I want to try it

* [README](../README.md): what labmux is, in sixty seconds without hardware.
* [quickstart.md](quickstart.md): the simulated demo bench in the terminal chat, the browser
  console and an MCP client, then your first real instrument.
* [demo-runbook.md](demo-runbook.md): a demonstration on the simulated bench, step by step -
  describe a manual workflow in the console's chat, approve the plan, save the automation, change it.
* [browser-demo.md](browser-demo.md): the same demonstration in a web page on claude.ai, nothing to
  install - the chat with Claude in a copy of your own, on your own Claude account; what is sent where,
  and how the page is built, tested and published.
* [faq.md](faq.md): API keys, models, Windows, and what happens when the model is wrong.
* [examples/](../examples/README.md): the example configurations, a Python script and a plugin
  package, and how to run each.

## I decide whether it may touch real equipment

* [SAFETY.md](../SAFETY.md): what labmux is not, the pipeline every request goes through, who may
  approve what, the emergency stop and what it cannot do, what is not implemented. Written to be
  read on its own.
* [deployment.md](deployment.md): running labmux next to real hardware - its own OS account,
  tokens, the audit log, backups, a pre-flight checklist.
* [drivers/index.md](drivers/index.md): every driver that ships, with its maturity.
* [roadmap.md](roadmap.md): what 0.1 leaves out.

## I want to connect an instrument

* [drivers/index.md](drivers/index.md): the drivers that exist, with a page for each real one:
  [Mettler-Toledo balances](drivers/mettler-sics.md), [New Era NE-1000 pumps](drivers/newera-ne1000.md),
  [Opentrons robots](drivers/opentrons.md), [SiLA 2 servers](drivers/sila2.md),
  [PyLabRobot liquid handlers](drivers/pylabrobot.md).
* [configuration.md](configuration.md): every key of `lab.yaml`, the safety policy with worked
  examples, simulation, transports, identity pinning.
* [declarative-drivers.md](declarative-drivers.md): a driver for a line-based instrument as a YAML
  file.
* [writing-drivers.md](writing-drivers.md): a driver in Python, from the manual to a driver that
  passes the conformance checks.

## I want to use it with a model

* [chat.md](chat.md): `labmux chat` in the terminal and the chat in the browser; models, backends,
  credentials.
* [mcp.md](mcp.md): the MCP server for Claude Desktop, Claude Code and other MCP clients; what a
  client can and cannot approve.
* [operator-console.md](operator-console.md): the operator console in the browser - approving,
  stopping, resetting.

## I want to build on it

* [concepts.md](concepts.md): devices, capabilities, commands, properties, units, risk, jobs,
  approvals, protocols, and the eleven tools a model sees.
* [capabilities.md](capabilities.md): every standard capability, command by command (generated from
  the code).
* [specification.md](specification.md): the standard as another implementation would need it -
  data model, naming and unit rules, the tool contract, versioning, conformance.
* [extending.md](extending.md): plugins for capabilities, transports, simulators, safety rules and
  model backends, in a package of your own.
* [related-work.md](related-work.md): SiLA 2, OPC UA LADS, the Opentrons HTTP API, PyLabRobot,
  PyVISA and SCPI, other instrument MCP servers, Autoprotocol - and how labmux relates to each.

## The project

* [CHANGELOG.md](../CHANGELOG.md): what is in each release.
* [CONTRIBUTING.md](../CONTRIBUTING.md): where help is needed, setting up, what a change must pass.
* [SECURITY.md](../SECURITY.md): reporting security and safety defects.
* [roadmap.md](roadmap.md): what is not done, as invitations to contribute.
