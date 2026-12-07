"""Record the scripted demonstration as a video that can be followed without sound.

This script plays the scenario of ``docs/demo-runbook.md`` through the real
operator console on the demo bench (``examples/demo/lab.yaml``), the same way
``rehearse.py`` does, but paced for a viewer, with the scripted stand-in of
``script.py`` in place of the model.  It needs no model and no API key.  It
writes an MP4, a shorter GIF and a poster frame (``walkthrough.mp4``,
``walkthrough.gif``, ``walkthrough-poster.png``).

The published walkthrough under ``docs/img/demo/`` is a different recording,
in which Claude wrote the model's answers through a bridge that is not part of
this repository ("The recorded walkthrough" in ``docs/demo-runbook.md``).
This script does not make that recording, and it does not write over it unless
``--out`` names that directory: by default its three files go to a directory
of their own, beside the scratch directory.

The steps of this recording:

1. the scientist describes the manual dilution series in the chat (typed key by key);
2. the model lists the instruments, writes a plan, checks it with a dry run and asks;
3. the scientist says yes; the approval card is scrolled through, its checks
   are ticked and Approve is pressed - nothing runs before that;
4. the run finishes and the model reports the absorbance readings;
5. the job is saved as an automation under a name;
6. in a new chat, Modify hands the saved steps back, and the scientist asks for a change;
7. the model changes the steps and checks them again; the change runs after approval.

What is real and what is not: the model in this recording is the scripted
stand-in of ``script.py``, not Claude, and every instrument on the bench is
simulated (100 times faster than real time).  The console, the safety
pipeline, the approval card, the jobs and the saved file are the real labmux
code.

What the recording adds, and nothing more: a headless browser has no visible
pointer, so this script draws one - a small dot that follows the mouse and
pulses on a click - with ``page.add_init_script``; and it sets a page zoom of
1.15 on the body (what the browser zoom of the runbook's "Just before you
press record" does) so that the text can be read at 1280 x 720.  No banner,
caption or text is added to the page.  The captions (the current step, and
all the time the line "Scripted stand-in for the model (not Claude). Every
instrument is simulated.") are put in a bar under the picture with ffmpeg
after the recording.  The GIF is the same recording at half the width, four
frames per second and 2.5 times the speed.

Record it from the top of the repository::

    .venv/bin/python examples/demo/record.py             # the files to /tmp/labmux-demo-recording-out
    .venv/bin/python examples/demo/record.py --work DIR  # scratch files (the lab, the raw video) in DIR,
                                                         # the files in DIR-out
    .venv/bin/python examples/demo/record.py --out DIR   # the files in DIR

It needs the ``web`` extra, Playwright with Chromium
(``pip install playwright && python -m playwright install chromium``), and
ffmpeg and ffprobe with the drawtext filter (libfreetype) and libx264.  It
contacts no remote service and needs no API key.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from rehearse import (  # noqa: E402
    FIRST_MESSAGE,
    MODIFY_MESSAGE,
    OPERATOR,
    SAVE_DESCRIPTION,
    SAVE_NAME,
    YES,
    _free_port,
)
from scenario import PROTOCOL_NAME, SECOND_NAME  # noqa: E402
from script import backend_factory  # noqa: E402

from labmux import Toolset  # noqa: E402
from labmux.automations import AutomationStore  # noqa: E402
from labmux.config import build_lab, load_config  # noqa: E402
from labmux.web import ConsoleServer, create_app, default_allowed_hosts  # noqa: E402

__all__ = ["FOOTER", "STEPS", "Director", "encode", "record"]

#: The caption of each step, in order; the bar under the picture shows the current one.
STEPS = (
    "1. The scientist describes the manual workflow",
    "2. The model lists the instruments, plans, and checks the plan with a dry run",
    "3. Approval on the card - nothing runs before it",
    "4. Results",
    "5. Saved under a name",
    "6. Reopened: Modify hands the saved steps back to the chat",
    "7. The change is checked, approved and run",
)
#: Shown under the step the whole time.
FOOTER = "Scripted stand-in for the model (not Claude). Every instrument is simulated."

WIDTH, HEIGHT = 1280, 720  # the picture of the page, in video pixels
ZOOM = 1.15  # the page zoom (on the body): the page is laid out 1113 CSS pixels wide
BAR = 96  # the caption bar under the picture
GIF_SPEED = 2.5  # the GIF plays this many times faster than the MP4
KEY_DELAY_MS = 28  # typing speed of the scientist
WORD_DELAY_S = 0.025  # the scripted model's pause between words
DEFAULT_WORK = Path("/tmp/labmux-demo-recording")


def default_out(work: Path) -> Path:
    """Where the three files go without ``--out``: beside the scratch directory, ``<work>-out``.

    Not inside it, which the next run empties, and not ``docs/img/demo/``: the published walkthrough
    there is a different recording, which this script must not write over by accident.
    """
    work = work.resolve()
    if not work.name:
        raise SystemExit(f"--work {work} has no name to put an output directory beside; give --out.")
    return work.with_name(f"{work.name}-out")


#: The page zoom, as the browser zoom the runbook asks for would set it.  It goes on the body, not on
#: the root element, so that the pointer below (a child of the root) is drawn where the mouse is.
ZOOM_JS = f"""
(() => {{
  const zoom = () => {{ document.body.style.zoom = "{ZOOM}"; }};
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", zoom);
  else zoom();
}})();
"""

#: The pointer, drawn by this script (a headless page has none).  It lives in the top layer as a
#: manual popover so that a modal dialog does not cover it, and it ignores the pointer itself.
POINTER_JS = r"""
(() => {
  const install = () => {
    if (document.getElementById("recording-pointer")) return;
    const dot = document.createElement("div");
    dot.id = "recording-pointer";
    dot.setAttribute("aria-hidden", "true");
    dot.popover = "manual";
    dot.style.cssText = [
      "position:fixed", "inset:auto", "left:0", "top:0", "width:20px", "height:20px",
      "margin:-10px 0 0 -10px", "padding:0", "overflow:visible", "border-radius:50%",
      "background:rgba(37,99,235,0.35)", "border:2px solid rgba(29,78,216,0.95)",
      "box-shadow:0 0 0 2px rgba(255,255,255,0.9)", "pointer-events:none", "display:none",
    ].join(";");
    document.documentElement.appendChild(dot);
    let above = null;
    const lift = () => {
      const modal = document.querySelector("dialog:modal");
      if (modal === above && dot.matches(":popover-open")) return;
      above = modal;
      if (dot.matches(":popover-open")) dot.hidePopover();
      dot.showPopover();
    };
    addEventListener("mousemove", (event) => {
      dot.style.display = "block";
      dot.style.transform = "translate(" + event.clientX + "px, " + event.clientY + "px)";
      lift();
    }, true);
    addEventListener("mousedown", () => {
      lift();
      dot.animate([{ scale: 1 }, { scale: 0.6 }, { scale: 1.5 }, { scale: 1 }], { duration: 500, easing: "ease-out" });
      dot.animate(
        [{ background: "rgba(37,99,235,0.85)" }, { background: "rgba(37,99,235,0.35)" }],
        { duration: 600, easing: "ease-out" },
      );
    }, true);
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", install);
  else install();
})();
"""

#: Scroll an element (or the page) to ``to`` over ``ms`` milliseconds, easing in and out.
SCROLL_JS = """
(el, to, ms) => new Promise((resolve) => {
  const box = el || document.scrollingElement;
  const from = box.scrollTop;
  const end = Math.max(0, Math.min(to, box.scrollHeight - box.clientHeight));
  const start = performance.now();
  const ease = (p) => (p < 0.5 ? 2 * p * p : 1 - Math.pow(-2 * p + 2, 2) / 2);
  const step = (now) => {
    const p = ms > 0 ? Math.min(1, (now - start) / ms) : 1;
    box.scrollTop = from + (end - from) * ease(p);
    if (p < 1) requestAnimationFrame(step);
    else resolve(box.scrollTop);
  };
  requestAnimationFrame(step);
})
"""

#: Where the last occurrence of ``needle`` begins inside a scrolled box, in the box's own
#: coordinates.  The chat's text arrives word by word, one text node each, so the text is searched
#: as a whole and the match mapped back to its node.
TEXT_TOP_JS = """
(box, needle) => {
  const nodes = [];
  let text = "";
  const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    nodes.push([node, text.length]);
    text += node.data;
  }
  const at = text.lastIndexOf(needle);
  if (at < 0) return null;
  let index = 0;
  while (index + 1 < nodes.length && nodes[index + 1][1] <= at) index += 1;
  const [node, offset] = nodes[index];
  const range = document.createRange();
  range.setStart(node, at - offset);
  range.setEnd(node, Math.min(node.data.length, at - offset + 1));
  const outer = box.getBoundingClientRect();
  const zoom = box.offsetHeight ? outer.height / box.offsetHeight : 1;  // scrollTop is in unzoomed pixels
  return (range.getBoundingClientRect().top - outer.top) / zoom + box.scrollTop;
}
"""


#: The part of the window in which an element can be seen: the window, less what the boxes that
#: scroll it (the conversation, the tray) cut off - [top, bottom] in pixels of the window.
VISIBLE_SPAN_JS = """
(el) => {
  let top = 0, bottom = window.innerHeight;
  for (let box = el.parentElement; box; box = box.parentElement) {
    if (!/(auto|scroll|hidden)/.test(getComputedStyle(box).overflowY)) continue;
    const r = box.getBoundingClientRect();
    top = Math.max(top, r.top);
    bottom = Math.min(bottom, r.bottom);
  }
  return [top, bottom];
}
"""


#: Where an element begins and ends inside the box that scrolls it, in the box's own coordinates.
CARD_EDGES_JS = """
(el) => {
  const box = el.closest(".transcript, .approval-cards");
  const outer = box.getBoundingClientRect();
  const zoom = box.offsetHeight ? outer.height / box.offsetHeight : 1;  // scrollTop is in unzoomed pixels
  const own = el.getBoundingClientRect();
  return [(own.top - outer.top) / zoom + box.scrollTop, (own.bottom - outer.top) / zoom + box.scrollTop];
}
"""


@dataclass
class Director:
    """Paces the recording for a viewer: moves the drawn pointer, types, scrolls, rests, and notes
    when each step begins (seconds since the page, and so the video, started)."""

    page: Any
    started: float = field(default_factory=time.monotonic)
    x: float = WIDTH / 2
    y: float = HEIGHT / 2
    marks: list[tuple[str, float]] = field(default_factory=list)

    def now(self) -> float:
        """Seconds since the video started."""
        return time.monotonic() - self.started

    def mark(self, caption: str) -> None:
        """The step with this caption begins now."""
        self.marks.append((caption, self.now()))
        print(f"[{self.now():6.1f} s] {caption}")

    async def rest(self, seconds: float) -> None:
        """Hold the view still, so the viewer can read it."""
        await asyncio.sleep(seconds)

    async def move_to(self, x: float, y: float) -> None:
        """Glide the pointer to ``(x, y)`` (pixels of the window)."""
        distance = math.hypot(x - self.x, y - self.y)
        frames = max(6, min(30, int(distance / 25)))
        x0, y0 = self.x, self.y
        for frame in range(1, frames + 1):
            p = frame / frames
            eased = p * p * (3 - 2 * p)
            await self.page.mouse.move(x0 + (x - x0) * eased, y0 + (y - y0) * eased)
            await asyncio.sleep(0.016)
        self.x, self.y = x, y

    async def reveal(self, target: Any, block: str = "center") -> None:
        """Scroll ``target`` (a locator) smoothly into view, through every scrolled box around it,
        and wait until it stands still."""
        await target.evaluate("(el, block) => el.scrollIntoView({block, behavior: 'smooth'})", block)
        await self.settle(target)

    async def settle(self, target: Any) -> None:
        """Wait until ``target`` stops moving (a smooth scroll has ended)."""
        last = None
        for _ in range(40):
            await asyncio.sleep(0.08)
            box = await target.bounding_box()
            place = None if box is None else (round(box["x"]), round(box["y"]))
            if place is not None and place == last:
                return
            last = place

    async def header(self) -> float:
        """Where the console's header (it stays at the top of the window) ends."""
        bottom: float = await self.page.locator("#top").evaluate("el => el.getBoundingClientRect().bottom")
        return bottom

    async def point_at(self, target: Any) -> None:
        """Bring ``target`` into view if it is not (the header covers the top of the window, and
        the conversation and the tray scroll by themselves and cut off what is outside them), and
        move the pointer to its middle.  A click on something cut off would make the browser
        scroll it first - and an Approve button that has just moved does not take the press."""
        box = await target.bounding_box()
        top, bottom = await target.evaluate(f"el => ({VISIBLE_SPAN_JS})(el)")
        top = max(top, await self.header())
        if box is None or box["y"] < top or box["y"] + box["height"] > bottom:
            await self.reveal(target)
            box = await target.bounding_box()
        assert box is not None
        await self.move_to(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await asyncio.sleep(0.25)

    async def click(self, target: Any) -> None:
        """Point at ``target``, then click it."""
        await self.point_at(target)
        await target.click()

    async def check(self, target: Any) -> None:
        """Point at a checkbox, then tick it."""
        await self.point_at(target)
        await target.check()
        await asyncio.sleep(0.3)

    async def type(self, target: Any, text: str) -> None:
        """Type ``text`` into ``target`` key by key, at the end of what is there."""
        await self.click(target)
        await target.press("End")
        await target.press_sequentially(text, delay=KEY_DELAY_MS)

    async def show_in_chat(self, needle: str, seconds: float = 0.9, rest: float = 0.0) -> None:
        """Scroll the conversation so that the last ``needle`` in it is at the top, then rest."""
        transcript = self.page.locator("#chat-body .transcript")
        top = await transcript.evaluate(f"(box, needle) => ({TEXT_TOP_JS})(box, needle)", needle)
        if top is None:
            raise RuntimeError(f"not in the conversation: {needle!r}")
        await transcript.evaluate(
            f"(box, [to, ms]) => ({SCROLL_JS})(box, to, ms)", [max(0.0, top - 10), seconds * 1000]
        )
        await self.rest(rest)

    async def chat_to_bottom(self, seconds: float = 0.6) -> None:
        """Scroll the conversation to its end, where new entries keep it."""
        transcript = self.page.locator("#chat-body .transcript")
        await transcript.evaluate(f"(box, ms) => ({SCROLL_JS})(box, box.scrollHeight, ms)", seconds * 1000)

    async def show_chat(self) -> None:
        """Bring the conversation into view: nothing to do, it fills the middle of the window and
        scrolls inside it (see :meth:`show_in_chat`)."""

    async def read_card(self, title: str, seconds: float) -> None:
        """Show the approval card for ``title`` from its top, then scroll slowly to its bottom,
        tick its checks and press Approve once it can be pressed."""
        from playwright.async_api import expect

        card = self.page.locator("article.card", has_text=title)
        await expect(card).to_be_visible(timeout=30_000)
        await self.settle(card)
        # The card is in the conversation (under the tool call that asked) or in the tray above the
        # message box; either scrolls by itself, not the page.
        box = self.page.locator("#chat-body .transcript, #approval-cards").filter(has=card)
        top: float = await card.evaluate(f"el => ({CARD_EDGES_JS})(el)[0]")
        await box.evaluate(f"(box, [to, ms]) => ({SCROLL_JS})(box, to, ms)", [max(0.0, top - 10), 800])
        await self.rest(2.0)
        bottom: float = await card.evaluate(f"el => ({CARD_EDGES_JS})(el)[1]")
        height: float = await box.evaluate("box => box.clientHeight")
        await box.evaluate(
            f"(box, [to, ms]) => ({SCROLL_JS})(box, to, ms)", [bottom - height + 12, seconds * 1000]
        )
        await self.rest(1.0)
        boxes = card.locator("input[type=checkbox]")
        for index in range(await boxes.count()):
            await self.check(boxes.nth(index))
        approve = card.get_by_role("button", name="Approve")
        await self.point_at(approve)
        # Approve rests for a moment after the card appears or moves; the scroll just moved it.
        await expect(approve).to_have_attribute("aria-disabled", "false", timeout=15_000)
        await self.rest(0.4)
        await approve.click()
        await expect(card).to_contain_text(f"Approved by {OPERATOR}", timeout=10_000)
        await self.rest(2.0)


#: Written into the scratch directory, so that a later run empties only a directory this script made.
_MARKER = ".labmux-demo-recording"


def _prepare(work: Path) -> None:
    """An empty scratch directory with a copy of the demo bench in it.

    The directory is emptied first, but only if it is empty already or this script made it: a
    mistyped ``--work`` (the repository, a home directory) must not be deleted.
    """
    if work.exists():
        if not work.is_dir() or (any(work.iterdir()) and not (work / _MARKER).is_file()):
            raise SystemExit(
                f"{work} exists and was not made by this script; it is left alone. "
                "Give --work a new or empty directory."
            )
        shutil.rmtree(work)
    (work / "video").mkdir(parents=True)
    (work / _MARKER).write_text("scratch files of examples/demo/record.py\n", encoding="utf-8")
    shutil.copy(HERE / "lab.yaml", work / "lab.yaml")


async def _play(page: Any, director: Director) -> None:
    """The scenario, paced for a viewer (the console is signed in and live)."""
    from playwright.async_api import expect

    chat = page.locator("#chat-body")
    composer = page.get_by_label("Message to the model")
    send = page.get_by_role("button", name="Send", exact=True)

    # 1. The manual workflow, in plain words.
    director.mark(STEPS[0])
    await director.rest(1.5)
    await director.show_chat()
    await director.type(composer, FIRST_MESSAGE)
    await director.rest(1.2)
    await director.click(send)

    # 2. Inventory, plan, dry run, question.
    director.mark(STEPS[1])
    await director.show_chat()
    await expect(chat).to_contain_text("Shall I run it?", timeout=60_000)
    await director.rest(1.0)
    await director.show_in_chat("1. Inventory.", rest=2.5)
    await director.show_in_chat("2. Plan.", rest=5.0)
    await director.show_in_chat("3. Check. The dry run passed", rest=4.5)

    # 3. Yes; the approval card.
    director.mark(STEPS[2])
    await director.type(composer, YES)
    await director.rest(0.5)
    await director.click(send)
    await director.read_card(PROTOCOL_NAME, seconds=12.0)

    # 4. The run and the report.
    director.mark(STEPS[3])
    await director.show_chat()
    await director.chat_to_bottom()
    await expect(chat).to_contain_text("hand it back to me.", timeout=60_000)
    await director.rest(0.8)
    await director.show_in_chat("6. Report.", rest=5.5)

    # 5. Save the job under a name.
    director.mark(STEPS[4])
    await director.click(page.get_by_role("button", name="as an automation").first)
    dialog = page.locator("dialog.save-dialog")
    await expect(dialog).to_be_visible()
    await director.rest(0.8)
    await page.locator("#save-name").fill("")
    await director.type(page.locator("#save-name"), SAVE_NAME)
    await page.locator("#save-description").fill("")
    await director.type(page.locator("#save-description"), SAVE_DESCRIPTION)
    await director.rest(1.2)
    await director.click(dialog.get_by_role("button", name="Save", exact=True))
    await expect(page.locator("#automation-list")).to_contain_text(SAVE_NAME)
    await director.reveal(page.locator("#automations"), block="center")
    await director.rest(3.5)

    # 6. Later: a new chat, Modify with the saved steps attached, the change.
    director.mark(STEPS[5])
    await director.click(page.get_by_role("button", name="New chat"))
    await director.rest(1.0)
    modify = page.get_by_role("button", name=f"Modify: {SAVE_NAME}")
    await director.point_at(modify)
    await director.rest(1.5)
    await director.click(modify)
    await expect(page.locator(".composer-attachment")).to_be_visible()
    await director.reveal(composer, block="center")
    await director.rest(2.5)
    await director.type(composer, MODIFY_MESSAGE)
    await director.rest(1.2)
    await director.click(send)

    # 7. The changed steps, checked; yes; the card; the report.
    director.mark(STEPS[6])
    await director.show_chat()
    await expect(chat).to_contain_text("Saved automation received", timeout=60_000)
    await expect(chat).to_contain_text("Shall I run it?", timeout=60_000)
    await director.rest(0.8)
    await director.show_in_chat("Saved automation received", rest=4.5)
    await director.show_in_chat("3. Check. The dry run passed", rest=3.0)
    await director.type(composer, YES)
    await director.rest(0.4)
    await director.click(send)
    await director.read_card(SECOND_NAME, seconds=8.0)
    await director.show_chat()
    await director.chat_to_bottom()
    await expect(chat).to_contain_text("replace the old one).", timeout=60_000)
    await expect(chat).to_contain_text("A12")
    await director.rest(0.8)
    await director.show_in_chat("6. Report.", rest=3.5)
    await director.chat_to_bottom(seconds=1.2)
    await director.rest(3.0)


@dataclass
class Take:
    """What one recording produced: the raw video, when the shown part begins and ends, and when
    each step begins (all in seconds of the raw video)."""

    video: Path
    begin: float
    end: float
    marks: list[tuple[str, float]]
    poster: float


async def record(work: Path) -> Take:
    """Serve the console for the demo bench, play the scenario in headless Chromium and record it."""
    from playwright.async_api import async_playwright, expect

    _prepare(work)
    config, _ = load_config(work / "lab.yaml")
    lab = build_lab(config, base_dir=work)
    token = secrets.token_urlsafe(24)
    port = _free_port()
    async with lab:
        app = create_app(
            lab,
            Toolset(lab),
            operator_token=token,
            backend_factory=backend_factory(delay_s=WORD_DELAY_S),
            allowed_hosts=default_allowed_hosts("127.0.0.1", port),
            extra_instructions=config.agent.instructions,
            automations=AutomationStore(work / "automations"),
        )
        server = ConsoleServer(app, host="127.0.0.1", port=port)
        info = await server.start()
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch()
                context = await browser.new_context(
                    viewport={"width": WIDTH, "height": HEIGHT},
                    record_video_dir=str(work / "video"),
                    record_video_size={"width": WIDTH, "height": HEIGHT},
                    reduced_motion="no-preference",
                    color_scheme="light",
                )
                await context.add_init_script(ZOOM_JS)
                await context.add_init_script(POINTER_JS)
                page = await context.new_page()
                director = Director(page)
                page.set_default_timeout(20_000)

                # Signing in is not shown: the video is cut to begin once the console is live.
                await page.goto(f"{info.url.rstrip('/')}/#token={token}")
                await page.get_by_label("Your name").fill(OPERATOR)
                await page.get_by_role("button", name="Sign in").click()
                await expect(page.locator("#connection")).to_have_text("live")
                # The Lab panel (devices, activity, audit log) is folded with its own button, as the
                # runbook asks: at 1280 x 720 and this zoom it would take a third of the width that
                # the conversation - the plan, the approval card, the readings - needs.  The header
                # with the emergency stop and the SIMULATED banner stays as it is.
                lab_button = page.locator("#toggle-lab")
                if await lab_button.get_attribute("aria-expanded") == "true":
                    await lab_button.click()
                await page.mouse.move(director.x, director.y)
                await asyncio.sleep(1.0)
                begin = director.now()
                await _play(page, director)
                await director.rest(1.5)
                end = director.now()
                poster = next(t for caption, t in director.marks if caption == STEPS[4]) - 2.0
                video = page.video
                if video is None:
                    raise RuntimeError("Playwright recorded no video of the page.")
                await context.close()
                raw = Path(await video.path())
                await browser.close()
        finally:
            await server.stop()
    return Take(raw, begin, end, director.marks, poster)


# -- after the recording: captions, encoding ------------------------------------------------------

_FONTS = (
    "/usr/share/fonts/opentype/inter/Inter-SemiBold.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
_SMALL_FONTS = (
    "/usr/share/fonts/opentype/inter/Inter-Regular.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def _font(candidates: tuple[str, ...], pattern: str) -> str:
    """The first font file of ``candidates`` that exists, else what fontconfig offers for ``pattern``."""
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    found = subprocess.run(
        ["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True, check=False
    ).stdout.strip()
    if found and Path(found).is_file():
        return found
    raise SystemExit(f"No font file for the captions; install one (looked for {', '.join(candidates)}).")


def _check_tools() -> None:
    """ffmpeg with drawtext and libx264, and ffprobe; stop with a plain message if one is missing."""
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise SystemExit(f"{tool} is needed to put the captions under the video; install ffmpeg.")
    filters = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    if " drawtext " not in filters:
        raise SystemExit(
            "This ffmpeg has no drawtext filter (it needs libfreetype); the captions cannot be drawn."
        )
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if " libx264 " not in encoders:
        raise SystemExit("This ffmpeg has no libx264 encoder; the MP4 cannot be written.")


def _duration(path: Path) -> float:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(json.loads(probe.stdout)["format"]["duration"])


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _quoted(path: Path) -> str:
    """``path`` as a quoted value in an ffmpeg filter graph."""
    return "'" + str(path).replace("'", "'\\''") + "'"


def _caption_filter(take: Take, work: Path) -> str:
    """The filter graph that pads the picture with a bar and writes the captions into it."""
    big, small = _font(_FONTS, "sans:bold"), _font(_SMALL_FONTS, "sans")
    length = take.end - take.begin
    parts = [f"[0:v]fps=25,pad={WIDTH}:{HEIGHT + BAR}:0:0:color=0x1f2933"]
    starts = [max(0.0, t - take.begin) for _, t in take.marks] + [length + 1]
    for index, (caption, _) in enumerate(take.marks):
        text = work / f"caption-{index + 1}.txt"
        text.write_text(caption, encoding="utf-8")
        parts.append(
            f"drawtext=fontfile={_quoted(Path(big))}:textfile={_quoted(text)}:fontsize=28:fontcolor=white:"
            f"x=28:y={HEIGHT + 16}:enable='gte(t,{starts[index]:.2f})*lt(t,{starts[index + 1]:.2f})'"
        )
    footer = work / "caption-footer.txt"
    footer.write_text(FOOTER, encoding="utf-8")
    parts.append(
        f"drawtext=fontfile={_quoted(Path(small))}:textfile={_quoted(footer)}:fontsize=19:fontcolor=0xd5dde6:x=28:y={HEIGHT + 60}"
    )
    return ",".join(parts) + "[v]"


def encode(take: Take, work: Path, out: Path) -> dict[str, Path]:
    """The MP4 with captions, the GIF and the poster frame, from the raw recording."""
    out.mkdir(parents=True, exist_ok=True)
    script = work / "captions.filter"
    script.write_text(_caption_filter(take, work), encoding="utf-8")
    mp4 = out / "walkthrough.mp4"
    length = take.end - take.begin
    _ffmpeg(
        "-ss", f"{take.begin:.3f}", "-t", f"{length:.3f}", "-i", str(take.video),
        "-filter_complex_script", str(script), "-map", "[v]", "-an",
        "-c:v", "libx264", "-preset", "slow", "-crf", "30", "-tune", "stillimage",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4),
    )  # fmt: skip

    poster = out / "walkthrough-poster.png"
    _ffmpeg("-ss", f"{take.poster - take.begin:.2f}", "-i", str(mp4), "-frames:v", "1", str(poster))

    # The GIF: half as wide, 4 frames per second and 2.5 times as fast, so the README shows the whole
    # story in under a minute and stays under 6 MB.
    gif = out / "walkthrough.gif"
    palette = work / "palette.png"
    chain = f"setpts=PTS/{GIF_SPEED},fps=4,scale=640:-1:flags=lanczos"
    _ffmpeg("-i", str(mp4), "-vf", f"{chain},palettegen=max_colors=96:stats_mode=diff", str(palette))
    _ffmpeg(
        "-i", str(mp4), "-i", str(palette),
        "-lavfi", f"{chain}[x];[x][1:v]paletteuse=dither=none:diff_mode=rectangle",
        str(gif),
    )  # fmt: skip
    return {"mp4": mp4, "gif": gif, "poster": poster}


def main() -> None:
    """Command line: ``record.py [--work DIR] [--out DIR]``."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--work",
        type=Path,
        default=DEFAULT_WORK,
        help="scratch directory (emptied first if this script made it)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"where the MP4, the GIF and the poster go (default: beside --work, {default_out(DEFAULT_WORK)})",
    )
    ns = parser.parse_args()
    out = ns.out if ns.out is not None else default_out(ns.work)
    _check_tools()
    take = asyncio.run(record(ns.work))
    files = encode(take, ns.work, out)
    print(f"Recorded {take.end - take.begin:.1f} s. Steps begin at (seconds into the video):")
    for caption, t in take.marks:
        print(f"  {t - take.begin:6.1f}  {caption}")
    for name, path in files.items():
        print(f"  {name:<6} {path.stat().st_size / 1e6:5.2f} MB  {path}")
    print(f"  raw video {_duration(take.video):.1f} s: {take.video}")


if __name__ == "__main__":
    main()
