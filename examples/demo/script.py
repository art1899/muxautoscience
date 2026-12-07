"""The scripted stand-in for the model in the rehearsal of the filmed demonstration.

The real demonstration talks to Claude.  The rehearsal (``rehearse.py``) cannot,
so it gives the console a :class:`~labmux.agent.scripted.ScriptedBackend` that
takes the turns a model following the demo bench's ``agent.instructions``
would take: inventory, plan, check (a dry run), ask, run, follow the job,
report, offer to save.  The second half starts from a saved automation handed
back in a chat message, changes it as the person asked, checks it again and
runs it.

The words are written here, so they are the same on every rehearsal; the real
model's words will differ.  What the tools return is real: the replies that
report results read them from the tool outcomes, never from this file.

Two chats, two backends: :func:`backend_factory` hands out :func:`first_half`
for the first chat and :func:`second_half` for the next one ("New chat"
before "Modify"), so either half can also be rehearsed on its own.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from labmux.agent.backend import ModelBackend, ModelReply, ToolOutcome
from labmux.agent.scripted import ScriptedBackend, call

sys.path.insert(0, str(Path(__file__).resolve().parent))  # scenario.py lies beside this file

from scenario import PROTOCOL_NAME, SECOND_NAME, first_steps, second_steps

__all__ = ["DELAY_S", "backend_factory", "first_half", "readings_table", "second_half"]

#: Pause between words, so the replies look typed on screen.
DELAY_S = 0.01

_FENCE = re.compile(r"```json\n(.*?)\n```", re.DOTALL)


def _data(outcomes: list[ToolOutcome]) -> dict[str, Any]:
    """The data of the last tool outcome, or an empty dict if there is none or it is not an object."""
    if not outcomes:
        return {}
    try:
        parsed = json.loads(outcomes[-1].text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def readings_table(job: dict[str, Any]) -> str:
    """The absorbance readings of a finished protocol job as a small plain-text table."""
    readings: list[dict[str, Any]] = []
    for step in job.get("steps", []):
        result = step.get("result") or {}
        if step.get("command") == "read_absorbance" and isinstance(result.get("readings"), list):
            readings = result["readings"]
    if not readings:
        return "(no absorbance reading in this job)"
    by_wavelength = {float(r["wavelength_nm"]): r["absorbance_au"] for r in readings}
    a450 = by_wavelength.get(450.0, {})
    a600 = by_wavelength.get(600.0, {})
    lines = ["Well   A450 (AU)   A600 (AU)   dilution"]
    for index, well in enumerate(a450):
        lines.append(f"{well:<6} {a450[well]:>9.3f}   {a600.get(well, float('nan')):>9.3f}   1:{2**index}")
    return "\n".join(lines)


def _ask(steps: list[dict[str, Any]], minutes: int) -> Callable[[list[ToolOutcome]], Any]:
    """Step 4 of the instructions: after the dry run, show the result and ask."""

    def reply(outcomes: list[ToolOutcome]) -> str:
        plan = _data(outcomes)
        if not plan.get("valid"):
            return (
                "3. Check. The dry run refused the plan:\n"
                + json.dumps(plan, indent=1)[:1500]
                + "\nI will not run it. Tell me what to change."
            )
        approvals = sum(1 for step in plan.get("steps", []) if step.get("needs_approval"))
        return (
            f"3. Check. The dry run passed: all {len(steps)} steps are within the instruments' limits "
            f"and every slot is declared. Nothing has moved yet.\n\n"
            f"4. Ask. {approvals} pipetting steps need your approval; labmux will show you the whole plan "
            f"once, on an approval card, before anything runs. The run takes about {minutes} simulated "
            "minutes (a few seconds on this bench, which runs 100 times faster than real time). Shall I run it?"
        )

    return reply


def _follow(outcomes: list[ToolOutcome]) -> Any:
    """Step 5: one look at the job, waiting until it has finished."""
    job = _data(outcomes)
    job_id = job.get("job_id")
    if not job_id:
        return "The run was not started: " + json.dumps(job)[:800]
    return ModelReply(
        "tool_calls",
        [call("get_job", job_id=job_id, wait_s=30)],
        text=(
            f"5. Run. Job {job_id} has finished ({job.get('status')}); fetching its results.\n"
            if job.get("finished")
            else f"5. Run. Job {job_id} is {job.get('status', 'under way')}; I am following it.\n"
        ),
    )


def _report(first: bool) -> Callable[[list[ToolOutcome]], str]:
    """Step 6 and 7: the results, read from the job, and the offer to save."""

    def reply(outcomes: list[ToolOutcome]) -> str:
        job = _data(outcomes)
        status = job.get("status")
        if status != "succeeded":
            return (
                f"6. Report. The job ended as {status!r}: {job.get('message', '')}. "
                "I will not try again on my own; the job's steps show where it stopped."
            )
        table = readings_table(job)
        offer = (
            "7. Save. If you want to reuse this, press Save on the job and give it a name; it then "
            "appears under Saved automations, where Run again and Modify hand it back to me."
            if first
            else "7. Save. Press Save on this job to keep this version too (a new name, or replace the old one)."
        )
        return (
            f"6. Report. All {len(job.get('steps', []))} steps finished. Absorbance of row A:\n\n"
            f"{table}\n\n"
            "A450 roughly halves from well to well, as a two-fold series should, until it reaches the "
            "empty plate's own absorbance (about 0.045 AU, the same as A600). All values are simulated.\n\n"
            + offer
        )

    return reply


def first_half(*, delay_s: float = DELAY_S) -> ScriptedBackend:
    """The first chat: from the person's description of the manual workflow to the offer to save."""
    steps = first_steps()
    plan = (
        "1. Inventory. This needs the liquid handler (deck: tips in slots 1 and 2, dye stock in A1 and "
        "buffer in A2 of the tube rack in slot 3, an empty assay plate in slot 4) and the plate reader. "
        "By hand: carry the plate from the liquid handler into the reader's drawer when it opens.\n\n"
        "2. Plan.\n"
        "  1. Declare the labware on the deck, slots 1 to 5, as the notes describe it.\n"
        "  2. 100 uL buffer (rack A2) into wells A2-A8 of the assay plate, one tip.\n"
        "  3. 200 uL dye stock (rack A1) into well A1.\n"
        "  4. Two-fold series: 100 uL from A1 to A2, A2 to A3 ... A7 to A8, mixing 3 times, fresh tip "
        "each time.\n"
        "  5. Open the reader's drawer (you put the plate in), close it.\n"
        "  6. Read absorbance of A1-A8 at 450 nm (the dye) and 600 nm (background).\n"
        "Assumed: the dye absorbs near 450 nm; A8 keeps 200 uL (the last 100 uL is not discarded).\n\n"
        "3. Check. Validating with a dry run."
    )
    return ScriptedBackend(
        [
            call("list_devices"),
            [
                call("describe_device", device_id="liquid_handler"),
                call("describe_device", device_id="plate_reader"),
            ],
            ModelReply(
                "tool_calls",
                [call("run_protocol", name=PROTOCOL_NAME, steps=steps, dry_run=True)],
                text=plan,
            ),
            _ask(steps, 4),
            ModelReply(
                "tool_calls",
                [call("run_protocol", name=PROTOCOL_NAME, steps=steps)],
                text="5. Run. Starting it; approve the plan on the card when it appears.",
            ),
            _follow,
            _report(first=True),
        ],
        delay_s=delay_s,
    )


def _saved_steps(text: str) -> list[dict[str, Any]] | None:
    """The steps of the saved automation in a hand-back message, or ``None``."""
    found = _FENCE.search(text)
    if not found:
        return None
    try:
        value = json.loads(found.group(1))
    except ValueError:
        return None
    if isinstance(value, dict):
        value = value.get("steps")
    return value if isinstance(value, list) else None


def second_half(*, delay_s: float = DELAY_S) -> ScriptedBackend:
    """The second chat: a saved automation comes back with a change to make."""
    backend: ScriptedBackend

    def change(_outcomes: list[ToolOutcome]) -> Any:
        saved = _saved_steps(backend.user_texts[-1]) if backend.user_texts else None
        if saved is None:
            return "I see no saved automation in your message. Use Modify on a saved automation."
        if saved != first_steps():
            return "These saved steps are not the ones this rehearsal script knows; the script stops here."
        steps = second_steps()
        return ModelReply(
            "tool_calls",
            [call("run_protocol", name=SECOND_NAME, steps=steps, dry_run=True)],
            text=(
                "Saved automation received (11 steps). What changes:\n"
                "  - the series runs over the whole row, A1-A12 (buffer into A2-A12, 11 transfers along "
                "the row) instead of A1-A8;\n"
                "  - new step before the read: shake the plate in the reader for 1 min at 600 rpm;\n"
                "  - the read covers A1-A12.\n"
                "Everything else is as saved.\n\n"
                "3. Check. Validating the changed plan with a dry run."
            ),
        )

    backend = ScriptedBackend(
        [
            change,
            _ask(second_steps(), 7),
            ModelReply(
                "tool_calls",
                [call("run_protocol", name=SECOND_NAME, steps=second_steps())],
                text="5. Run. Starting it; approve the plan on the card when it appears.",
            ),
            _follow,
            _report(first=False),
        ],
        delay_s=delay_s,
    )
    return backend


def backend_factory(*, delay_s: float = DELAY_S) -> Callable[[], ModelBackend]:
    """Fresh backends for the console's chats: the first half, then the second, then one that says so."""
    queue: list[Callable[..., ScriptedBackend]] = [first_half, second_half]

    def make() -> ModelBackend:
        if queue:
            return queue.pop(0)(delay_s=delay_s)
        return ScriptedBackend(["The rehearsal script has two chats; this third one has nothing to say."])

    return make
