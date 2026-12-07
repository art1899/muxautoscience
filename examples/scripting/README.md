# Scripting a lab from Python, without a model

`warm_and_stir.py` drives a lab from an ordinary Python script: warm a hotplate to 65 degC, wait
until it is there, stir for two minutes, switch the heating off. No language model is involved.
The requests go through the same safety pipeline as a model's would - parameter checks, limits,
interlocks, approvals, the emergency stop - and every step is written to the lab's audit log.

`lab.yaml` next to it is a lab with one simulated hotplate stirrer whose simulated time runs 60
times faster than real time. Run it from this directory, in the environment where labmux is
installed:

```bash
python warm_and_stir.py
```

```text
set_temperature 65 degC: succeeded
plate at 64.0 degC
start_stirring 400 rpm for 120 s: succeeded
stop_temperature_control: succeeded
set_temperature 90 degC: denied - approval_unavailable: stirrer_1.set_temperature needs human approval (risk: moderate), but no approval channel is attached
audit log: /path/to/examples/scripting/.labmux/audit.jsonl
```

It takes about five seconds. The plate temperature printed varies a little from run to run,
because the simulation follows the real clock. The lab keeps its state (the audit log and the
emergency-stop latch) in `.labmux/` next to `lab.yaml`.

## What the script shows

**The calls.** `Lab.from_config(path)` builds the lab; `async with lab:` connects the devices
and, at the end, closes the lab (which cancels unfinished jobs and stops no device). If the lab's
emergency stop is engaged when it starts, it connects none of them: `lab.read` then raises
`DeviceNotConnectedError` ("not connected: the emergency stop is engaged") until a person resets
the stop.
`lab.execute(device, command, params, ctx=...)` checks a request, runs it as a job and waits for
it - by default up to 30 s; `wait_s=None` waits as long as the command takes. The returned job
has `state` (`succeeded`, `failed`, `cancelled`, `denied`, ...), `result` and `error`.
`lab.read(device, [names])` reads properties; `lab.sleep(seconds)` waits in lab time, which is
shorter in a sped-up simulated lab.

**Who is asking.** Every request carries a `CallContext`. Its `actor` (`script:warm_and_stir`)
is what the audit log records as the requester.

**Approvals.** On this hotplate, setting more than 60 degC is moderate risk, and with the default
safety policy moderate risk needs a person's approval - in simulation too. A script has no person
to ask, so `lab.yaml` gives a *standing approval*: an approval given in advance by whoever is
responsible for the bench, scoped to one device, one command and temperatures up to 70 degC,
with a reason that is recorded with every use. The last request (90 degC) is outside it. Without
an approval channel the lab does not wait: the job ends at once as `denied` with the error code
`approval_unavailable`. A request that is refused outright (a value outside the device's
limits, an interlock, the emergency stop) is not turned into a job at all:
`lab.execute` raises a `labmux.errors.LabmuxError` subclass instead.

**The record.** `labmux audit tail` and `labmux audit verify` read the audit log of the
configuration in the current directory:

```bash
labmux audit verify
```

```text
/path/to/examples/scripting/.labmux/audit.jsonl: intact - 14 record(s), checked against 1 anchor(s) in /path/to/examples/scripting/.labmux/audit.anchors.jsonl.
```

## Against a real instrument

The script does not change; `lab.yaml` does. Replace the device's `driver:` with the driver of
your hotplate stirrer and give it a `transport:` section (see
[configuration.md](../../docs/configuration.md) and the
[list of drivers](../../docs/drivers/index.md)). `simulation.time_scale` is then ignored - a lab with real hardware runs
in real time - and a request through a driver of maturity `experimental` needs a person's
approval unless a standing approval covers it. Write standing approvals for an unattended script
as narrowly as this one: one device, one command, bounded parameters, a reason.

A lab is operated by one process at a time: while this script runs, `labmux serve` or
`labmux chat` on the same configuration is refused, and the other way round.
