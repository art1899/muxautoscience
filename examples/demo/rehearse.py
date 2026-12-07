"""Rehearse the filmed demonstration through the real operator console, in a browser.

What it does, stage by stage, with a screenshot of each (``docs/img/demo/``):

1. serves the console for the demo bench (``examples/demo/lab.yaml``, copied
   into a scratch directory) with a scripted stand-in for the model
   (``script.py``) instead of Claude, and signs in;
2. types the scientist's description of the manual workflow; the "model"
   lists the instruments, writes the plan, checks it with a dry run and asks;
3. answers "yes"; the approval card shows the plan; the rehearsal approves it;
4. waits for the run and the report of the readings;
5. saves the protocol job as ``dye-dilution-row-a``;
6. opens a new chat, presses Modify on the saved automation and asks for the
   change; the "model" changes the steps and checks them again;
7. answers "yes", approves the card, waits for the report.

Everything is real except the model: the console, the safety pipeline, the
approval card, the simulated instruments and the saved file.  Run it from the
top of the repository::

    .venv/bin/python examples/demo/rehearse.py            # headless, screenshots to docs/img/demo/
    .venv/bin/python examples/demo/rehearse.py --headed   # watch it in a window

It needs the ``web`` extra and Playwright with Chromium
(``pip install playwright && python -m playwright install chromium``).
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from scenario import PROTOCOL_NAME, SECOND_NAME  # noqa: E402
from script import backend_factory  # noqa: E402

from labmux import Toolset  # noqa: E402
from labmux.automations import AutomationStore  # noqa: E402
from labmux.config import build_lab, load_config  # noqa: E402
from labmux.web import ConsoleServer, create_app, default_allowed_hosts  # noqa: E402

__all__ = ["FIRST_MESSAGE", "MODIFY_MESSAGE", "SAVE_NAME", "YES", "rehearse"]

#: What the scientist types, word for word (the runbook quotes these).
FIRST_MESSAGE = (
    "Every morning I make a two-fold dilution series of our yellow dye by hand: 100 uL buffer into "
    "A2 to A8 of a 96-well plate, 200 uL dye stock into A1, then 100 uL from each well to the next, "
    "mixing each time. Then I read the absorbance at 450 nm on the plate reader. Can you automate that?"
)
YES = "Yes, run it."
SAVE_NAME = "dye-dilution-row-a"
SAVE_DESCRIPTION = "Two-fold dye series in A1-A8, read at 450/600 nm"
#: Typed after what Modify puts in the box ('Change the saved automation "...": ').
MODIFY_MESSAGE = (
    "run the series over the whole row, A1 to A12, and shake the plate for 1 minute before reading."
)

OPERATOR = "Dr. Rivera"
DEFAULT_WORK = Path("/tmp/labmux-demo-rehearsal")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


class Stage:
    """Times the stages and takes their screenshots."""

    def __init__(self, page: Any, out: Path) -> None:
        self.page = page
        self.out = out
        self.number = 0
        self.started = time.monotonic()
        self.times: list[tuple[str, float]] = []

    async def shot(self, name: str, part: Any = None, top: Any = None, whole: bool = False) -> None:
        """Screenshot ``part`` (a locator) or, without one, the window as it is.

        ``top``: a locator inside the conversation to scroll to the top of it first (the
        conversation scrolls inside its column, and an approval card can be taller than it).
        ``whole``: ``part`` sits in the conversation and may be taller than it (an approval card of
        11 steps is); the window is made tall enough to show all of it for the picture, then given
        its size back.
        """
        self.number += 1
        elapsed = time.monotonic() - self.started
        self.times.append((name, elapsed))
        path = self.out / f"{self.number:02d}-{name}.png"
        if top is not None:
            await top.evaluate("el => el.scrollIntoView({block: 'start'})")
        if part is not None and whole:
            size = self.page.viewport_size
            box = await part.bounding_box()
            if box is not None and box["height"] + 400 > size["height"]:
                # 400 pixels: the header above the conversation and the message box below it.
                await self.page.set_viewport_size(
                    {"width": size["width"], "height": int(box["height"]) + 400}
                )
            await part.evaluate("el => el.scrollIntoView({block: 'start'})")
            # A card that has moved shows its Approve at rest for 0.7 s; the picture is taken after.
            await self.page.wait_for_timeout(1000)
            await part.screenshot(path=str(path))
            await self.page.set_viewport_size(size)
        elif part is not None:
            await part.scroll_into_view_if_needed()
            await part.screenshot(path=str(path))
        else:
            await self.page.screenshot(path=str(path))
        print(f"[{elapsed:6.1f} s] stage {self.number}: {name} -> {path}")
        self.started = time.monotonic()


async def _send(page: Any, text: str, *, append: bool = False) -> None:
    composer = page.get_by_label("Message to the model")
    if append:
        await composer.press("End")
        await composer.type(text)
    else:
        await composer.fill(text)
    await composer.press("Enter")


async def _approve(page: Any, title: str) -> None:
    """Tick every check on the card for ``title`` and press Approve once it can be pressed."""
    from playwright.async_api import expect

    card = page.locator("article.card", has_text=title)
    await expect(card).to_be_visible(timeout=30_000)
    await card.scroll_into_view_if_needed()
    boxes = card.locator("input[type=checkbox]")
    for index in range(await boxes.count()):
        await boxes.nth(index).check()
    approve = card.get_by_role("button", name="Approve")
    await expect(approve).to_have_attribute("aria-disabled", "false", timeout=15_000)


async def _press_approve(page: Any, title: str) -> None:
    from playwright.async_api import expect

    card = page.locator("article.card", has_text=title)
    approve = card.get_by_role("button", name="Approve")
    # Bring Approve into view before pressing it: a press that scrolls the card moves it, and a card
    # that has just moved takes a press only once it has come to rest (the page refuses it with
    # "just appeared or moved").  Scrolling for the screenshot moved it too.
    await approve.scroll_into_view_if_needed()
    for _ in range(5):
        await expect(approve).to_have_attribute("aria-disabled", "false", timeout=15_000)
        await approve.click()
        try:
            await expect(card).to_contain_text(f"Approved by {OPERATOR}", timeout=3_000)
            return
        except AssertionError:
            continue  # refused because it had just moved: it rests, then the same press counts
    await expect(card).to_contain_text(f"Approved by {OPERATOR}", timeout=10_000)


def _prepare(work: Path, out: Path) -> None:
    """An empty scratch directory with the demo bench's lab.yaml in it, and the screenshot directory."""
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(HERE / "lab.yaml", work / "lab.yaml")


async def rehearse(work: Path, out: Path, *, headed: bool, delay_s: float) -> None:
    """Run the whole rehearsal once; raises (with Playwright's message) at the first stage that fails."""
    from playwright.async_api import async_playwright, expect

    _prepare(work, out)
    config, _ = load_config(work / "lab.yaml")
    lab = build_lab(config, base_dir=work)
    token = secrets.token_urlsafe(24)
    port = _free_port()
    async with lab:
        app = create_app(
            lab,
            Toolset(lab),
            operator_token=token,
            backend_factory=backend_factory(delay_s=delay_s),
            allowed_hosts=default_allowed_hosts("127.0.0.1", port),
            extra_instructions=config.agent.instructions,
            automations=AutomationStore(work / "automations"),
        )
        server = ConsoleServer(app, host="127.0.0.1", port=port)
        info = await server.start()
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=not headed)
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 1300}, color_scheme="light"
                )
                page = await context.new_page()
                page.set_default_timeout(20_000)
                stage = Stage(page, out)
                chat = page.locator("#chat-body")

                # 1. Sign in.
                await page.goto(f"{info.url.rstrip('/')}/#token={token}")
                await page.get_by_label("Your name").fill(OPERATOR)
                await page.get_by_role("button", name="Sign in").click()
                await expect(page.locator("#connection")).to_have_text("live")
                await stage.shot("signed-in")

                # 2. The manual workflow, in plain words; inventory, plan, dry run, question.
                await _send(page, FIRST_MESSAGE)
                await expect(chat).to_contain_text("Shall I run it?", timeout=30_000)
                await stage.shot("plan-and-dry-run", page.locator("#chat"))

                # 3. Yes; the approval card.
                await _send(page, YES)
                await _approve(page, PROTOCOL_NAME)
                await stage.shot(
                    "approval-card", page.locator("article.card", has_text=PROTOCOL_NAME), whole=True
                )
                await _press_approve(page, PROTOCOL_NAME)

                # 4. The run and the report.
                await expect(chat).to_contain_text("6. Report.", timeout=60_000)
                await expect(chat).to_contain_text("hand it back to me.")
                await stage.shot("results", page.locator("#chat"))

                # 5. Save the job under a name.
                await page.get_by_role("button", name="as an automation").first.click()
                await page.locator("#save-name").fill(SAVE_NAME)
                await page.locator("#save-description").fill(SAVE_DESCRIPTION)
                await stage.shot("save-dialog", page.locator("dialog.save-dialog"))
                await (
                    page.locator("dialog.save-dialog").get_by_role("button", name="Save", exact=True).click()
                )
                await expect(page.locator("#automation-list")).to_contain_text(SAVE_NAME)
                await stage.shot("saved", page.locator("#automations"))
                assert (work / "automations" / f"{SAVE_NAME}.yaml").is_file()

                # 6. Later: a new chat, Modify, the change; the "model" edits and checks again.
                await page.get_by_role("button", name="New chat").click()
                await page.get_by_role("button", name=f"Modify: {SAVE_NAME}").click()
                await _send(page, MODIFY_MESSAGE, append=True)
                await expect(chat).to_contain_text("Saved automation received", timeout=30_000)
                await expect(chat).to_contain_text("Shall I run it?", timeout=30_000)
                await stage.shot("change-and-dry-run", page.locator("#chat"))

                # 7. Yes, approve, report.
                await _send(page, YES)
                await _approve(page, SECOND_NAME)
                await stage.shot(
                    "approval-card-changed", page.locator("article.card", has_text=SECOND_NAME), whole=True
                )
                await _press_approve(page, SECOND_NAME)
                await expect(chat).to_contain_text("6. Report.", timeout=60_000)
                await expect(chat).to_contain_text("A12")
                await expect(chat).to_contain_text("replace the old one).")
                await stage.shot("results-changed", page.locator("#chat"))
                await browser.close()
        finally:
            await server.stop()
    print("Rehearsal complete. Seconds per stage (real time, from the previous screenshot):")
    for name, seconds in stage.times:
        print(f"  {name:<24} {seconds:6.1f}")


def main() -> None:
    """Command line: ``rehearse.py [--headed] [--work DIR] [--out DIR] [--delay S]``."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--work", type=Path, default=DEFAULT_WORK, help="scratch directory (emptied first)")
    parser.add_argument("--out", type=Path, default=HERE.parent.parent / "docs" / "img" / "demo")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument(
        "--delay", type=float, default=0.01, help="seconds between the scripted model's words"
    )
    ns = parser.parse_args()
    asyncio.run(rehearse(ns.work, ns.out, headed=ns.headed, delay_s=ns.delay))


if __name__ == "__main__":
    main()
