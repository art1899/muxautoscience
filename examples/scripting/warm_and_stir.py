"""Run a short procedure on a lab from Python, with no language model involved.

Warm a hotplate to 65 degC, wait until it is there, stir for two minutes,
switch the heating off - then ask for 90 degC, which nobody has approved, to
show what a script gets back when a request needs a person.  Every request
goes through the same safety pipeline as a model's would, and every step is
written to the lab's audit log.

    python warm_and_stir.py            # uses lab.yaml next to this file
    python warm_and_stir.py other.yaml

The lab in lab.yaml is simulated; the same script runs unchanged against a
lab whose ``stirrer_1`` is a real instrument.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from labmux import CallContext, Job, Lab

#: Who is asking, as the audit log will show it.
ME = CallContext(actor="script:warm_and_stir")


def show(what: str, job: Job) -> None:
    """One line per request: what was asked and how it ended."""
    outcome = job.state.value
    if job.error:
        outcome += f" - {job.error['code']}: {job.error['message']}"
    print(f"{what}: {outcome}")


async def main(config: Path) -> None:
    lab = Lab.from_config(config)
    async with lab:  # connects every device; closing it cancels unfinished jobs
        job = await lab.execute("stirrer_1", "set_temperature", {"temperature_c": 65}, ctx=ME)
        show("set_temperature 65 degC", job)

        # Poll the plate until it is within one degree, at most ten (lab) minutes.
        for _ in range(120):
            reading = await lab.read("stirrer_1", ["temperature_c"])
            if reading["temperature_c"]["value"] >= 64:
                break
            await lab.sleep(5)  # lab time: shorter in a sped-up simulation
        print(f"plate at {reading['temperature_c']['value']:.1f} degC")

        # A timed command: execute() waits for it to finish (wait_s=None: no limit).
        job = await lab.execute(
            "stirrer_1", "start_stirring", {"speed_rpm": 400, "duration_s": 120}, ctx=ME, wait_s=None
        )
        show("start_stirring 400 rpm for 120 s", job)

        job = await lab.execute("stirrer_1", "stop_temperature_control", ctx=ME)
        show("stop_temperature_control", job)

        # Beyond the standing approval in lab.yaml: this needs a person, and a script has none
        # to ask. The job is denied at once instead of waiting.
        job = await lab.execute("stirrer_1", "set_temperature", {"temperature_c": 90}, ctx=ME)
        show("set_temperature 90 degC", job)

    print(f"audit log: {lab.audit.path}")


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    asyncio.run(main(Path(sys.argv[1]) if len(sys.argv) > 1 else here / "lab.yaml"))
