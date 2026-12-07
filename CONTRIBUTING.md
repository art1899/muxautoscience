# Contributing to labmux

Thank you for looking at this. labmux is only as useful as the instruments it reaches and only as
trustworthy as its checks, and both grow through contributions. This page says where help is needed
most, how to set up, and what a change has to satisfy.

Everyone taking part is expected to follow the [code of conduct](CODE_OF_CONDUCT.md).

## Where help is needed most

1. **Reports from real hardware.** No driver in this repository has been run against its instrument by
   its author; they are written from manuals and tested against emulators, and they say so
   (`maturity: experimental`). If you have the instrument, write a `lab.yaml` that names it (driver,
   transport, `identity:`), work through the "Before you trust this driver" section of its page, run
   `labmux check -c lab.yaml --driver <name> --connect`, and tell us what happened - good or bad. That
   is the single most valuable contribution. `--connect` sends no command, but connecting runs the
   driver's connect sequence, which acts on some instruments (the confirmation lists what the drivers
   declare in `connect_effects`; the NE-1000 driver writes to the pump, the PyLabRobot bridge
   initialises the robot). Use the "Hardware report" issue form; attach the output and the
   instrument's firmware version.
2. **Drivers** for instruments you own. Most bench instruments need a page of YAML, not Python: see
   [docs/declarative-drivers.md](docs/declarative-drivers.md). For protocols with checksums, binary
   framing or state machines, see [docs/writing-drivers.md](docs/writing-drivers.md).
3. **Capabilities** the standard does not cover yet (see "Changing the standard" below).
4. **Transports, safety rules and model backends** - all are plugins; see
   [docs/extending.md](docs/extending.md).
5. **Documentation**, especially anything that confused you on your first day.

You do not have to contribute *to this repository* to extend labmux: drivers, capabilities, transports,
safety rules and backends can live in your own package and are discovered through Python entry points.
Contribute here when others would benefit from having it in the box.

## Setting up

Python 3.11 or newer.

```bash
python -m venv .venv
```

```bash
.venv/bin/pip install -e '.[dev]'
```

Before you send a change, run what CI runs:

```bash
.venv/bin/ruff format src tests examples/browser
```

```bash
.venv/bin/ruff check src tests examples/browser
```

```bash
.venv/bin/mypy
```

```bash
.venv/bin/python -m pytest tests -q
```

(`ruff format --check` and `ruff check` are what CI runs; `mypy` checks `src/labmux` as configured
in `pyproject.toml`. CI runs the tests on Python 3.11, 3.12 and 3.13, and once more on Python 3.11
with the lowest versions the declared dependencies resolve to, so that a floor in `pyproject.toml`
is a tested one: `uv pip install --resolution lowest-direct -e '.[dev]'` into an environment outside
the checkout. Raise a floor when a change needs a newer release.)

Tests never need hardware, a network beyond `127.0.0.1`, or an API key. Tests that would need an
instrument carry the marker `hardware` and are not run by default: `pyproject.toml` passes
`-m 'not hardware'`. Run them on purpose, with the instrument attached, with
`python -m pytest -m hardware`; if you pass a `-m` of your own for another reason, keep
`and not hardware` in it, because a `-m` on the command line replaces the default. Browser tests of
the operator console carry the marker `e2e` and are skipped when Playwright is not installed, and
each one is skipped with "run: python -m playwright install chromium" when Playwright is installed
without its Chromium. To run them, install both, once: `python -m pip install -e '.[dev,e2e]'`, then
`python -m playwright install chromium`.

The browser demonstration (`examples/browser/`) copies labmux's package and the console's page into a
web page, replacing a few exact lines of `index.html` and `app.js`; a change to the console or the demo
bench can break it. CI checks it in a job of its own (`browser-demo`); to run its tests yourself, see
[docs/browser-demo.md](docs/browser-demo.md#building-and-testing-it).

## What a change has to satisfy

**Safety is the product.** A lab is a place where software mistakes become physical. Changes are
reviewed against these rules first, and a change that breaks one will not be merged however useful it is:

* Fail closed. When a check cannot be made - a file cannot be written, a reply does not parse, an
  approval channel is missing - nothing happens on the instrument, and the error says why and what to do.
* Nothing a model can call may approve a request, reset the emergency stop, lower a risk level, widen a
  limit, or switch a device between simulated and real. Those belong to people.
* Never claim what was not observed. A command "succeeded" when the instrument confirmed it, not when
  the bytes were sent. A driver moves beyond `experimental` when people ran it on the instrument (see the
  maturity levels below), never because its tests pass against an emulator.
* Every number has a unit, in its name (`temperature_c`, `volume_ul`) or its schema. Every command that
  starts something has a stop. The lint enforces both (`labmux.lint`).
* Text from instruments, configuration files and models is untrusted wherever it is shown or sent on.
* An existing test is never weakened to make a change pass. If a test is wrong, say so in the pull
  request and fix it separately.

**Quality bar.** Type hints throughout (`mypy --strict` passes); a docstring on every public name that
says what it is for; error messages with a `hint` that tells the reader - often a language model,
sometimes an operator at two in the morning - what to do next; tests for the failure paths (timeouts,
refusals, malformed replies, cancellation), since those are the ones that hurt in a lab.

**No test may depend on a timer firing less than 50 ms late.** On Windows a wait with a timeout ends
on a tick of the system timer, 15.6 ms apart, and a busy CI runner adds more: `asyncio.sleep(0.001)`
can take 16 ms or longer there. A test that needs a timer to be punctual - a reply scripted to come
50 ms before a 100 ms limit, a simulated step that must still be under way after a few milliseconds,
a simulation run so fast that every late millisecond is a simulated second - passes on Linux and fails
on Windows now and then. Wait for the thing the test checks rather than for a fixed time, and leave
margins of a large multiple of 50 ms. To check, run the suite with every event-loop timer stretched
to the next 50 ms tick (Linux and macOS; it emulates only the event loop's timers, not Windows - see
`tests/coarse_timers.py`), as the CI job `coarse-timers` does:

```bash
LABMUX_COARSE_TIMERS=0.05 .venv/bin/python -m pytest tests -q
```

## Adding a driver

```bash
labmux new-driver acme.thermo_bath --capability temperature_control
```

creates a starting point (add `--yaml` for a declarative driver). Then:

* implement the capability's commands - its docstrings are the contract, including the paragraph for
  driver authors;
* narrow the standard's ranges to the instrument (`limits`), raise risk where the instrument warrants it;
* implement `stop()`: the safe state, idempotent, quick;
* if connecting does more than ask the instrument (writes settings, homes, initialises), say so in
  `connect_effects`;
* provide an emulator or scripted exchanges so that the driver's own parsing runs in tests;
* run the conformance kit until it is clean. Until the package is installed (`pip install -e
  acme-thermo-bath`), the name `acme.thermo_bath` is unknown, so name the driver by its file:
  `labmux check --driver acme-thermo-bath/src/acme_thermo_bath/driver.py` (the scaffold's `Next:`
  lines say the same);
* document what you could not verify, in a section "Before you trust this driver".

Maturity levels are a promise to users, so they are strict. They are the values of `labmux.Maturity`,
with the meanings the code gives them:

| Level | Meaning |
|---|---|
| `simulated` | No hardware involved: one of labmux's own simulators. Reserved for transport-less subclasses of `labmux.sim.SimDevice`; a driver never declares it. |
| `experimental` | Written from the documentation and run against an emulator only. labmux supervises experimental drivers on real instruments more closely by default. |
| `community` | Reported working on real hardware by at least one lab. |
| `verified` | Tested on real hardware by the maintainers of the driver. |

Passing the conformance kit, on an emulator or on the instrument, does not change the level by
itself. A driver moves to `community` when at least one lab reports it working (link the hardware
reports in the pull request), and to `verified` when its maintainers have tested it on the instrument;
that pull request records in the driver's documentation what they tested, on which model and
firmware, with the conformance output.

## Changing the standard

The capability library (`src/labmux/capabilities/`) is a promise to every driver author and to every
model that reads it, so it changes slowly:

* Open an issue first ("Capability proposal") describing the operation, at least two instruments from
  different vendors that it fits, and what a model would want to say to them.
* Names are permanent and global: a command or property name means one thing across the whole library.
* A new capability comes with its simulator (`src/labmux/sim/`), passes `lint_capability` and
  `lint_library` with no findings, and is exercised by the conformance kit.
* Removing or re-typing an existing member needs a new major version of the specification
  (`SPEC_VERSION`); adding an optional member does not.

Device-specific operations do not need the standard at all: a driver can add its own commands next to
the standard ones, and they get the same safety pipeline.

## Pull requests

* One topic per pull request; describe what changes for a user and how you tested it.
* Add a line to `CHANGELOG.md` under "Unreleased".
* Contributions are accepted under the project's licence, Apache-2.0 (section 5 of the licence:
  what you submit for inclusion is licensed under the same terms).

## Reporting problems

* A bug, a missing feature, a confusing page: open an issue.
* A **safety defect** - labmux or a driver did something on an instrument that it should have refused,
  failed to stop, or reported a state that was not true - see [SAFETY.md](SAFETY.md).
* A **security vulnerability** - see [SECURITY.md](SECURITY.md); please do not open a public issue.
