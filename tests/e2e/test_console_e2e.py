"""The operator console's page, driven in a real browser against a lab of toy devices.

These tests open the page in Playwright's Chromium, sign in through the link
the terminal prints, and do what an operator does: decide on requests that a
scripted model (or an MCP-like caller) makes, stop everything and reset,
look at a device, follow a job, and survive a cut event stream.  The model is
always a :class:`~labmux.agent.ScriptedBackend`; nothing leaves ``127.0.0.1``.

Every test also checks what must never happen: an error on the browser's
console or in the page, a Content-Security-Policy violation, or a request to
anything but the console's own files and API.  The hostile-text test puts
markup and script into a device name, a model reply, a protocol title and a
tool error and checks that each shows up as plain text and does nothing.

The module is skipped when Playwright is not installed, and each test when
Playwright is installed without its Chromium (the skip says to run
``python -m playwright install chromium``), so that a CI job or a checkout
without browsers stays green.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

pytest.importorskip(
    "playwright.async_api", reason="the console's browser tests need Playwright with Chromium"
)

from playwright.async_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Page,
    Playwright,
    Request,
    async_playwright,
    expect,
)
from playwright.async_api import Error as PlaywrightError

from labmux import Capability, Device, Lab, Maturity, Risk, command
from labmux.agent import ModelBackend, ScriptedBackend, ToolOutcome, call
from labmux.automations import AutomationStore
from labmux.context import CallContext
from labmux.errors import CommandStoppedError, DeviceError
from labmux.safety import SafetyPolicy
from labmux.tools import Toolset
from labmux.web import ConsoleServer, create_app, default_allowed_hosts
from toys import ToyCentrifuge, ToyHeaterShaker, ToyScale

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]

#: How long a test waits for the page to show what it must show, in ms.  Generous: a loaded CI
#: runner can be many times slower than a laptop, and a wait that ends early fails a page that
#: was right.  What the page itself must do and when (how long Approve waits, ...) is never
#: loosened to match; only how long the test is prepared to look for it.
WAIT_MS = 15_000
expect.set_options(timeout=WAIT_MS)
#: LABMUX_E2E_CPU_THROTTLE=10 runs every page ten times slower (Chromium's CPU throttle), to
#: find out locally what a slow runner does to these tests.
CPU_THROTTLE = float(os.environ.get("LABMUX_E2E_CPU_THROTTLE", "1"))

TOKEN = "e2e-Operator-Token-7f3a9c1d5b2e8046a1c3"
OPERATOR = "pat"
DESKTOP = {"width": 1280, "height": 800}
TABLET = {"width": 820, "height": 1180}
MODEL = CallContext(actor="model:claude", source="mcp", session_id="mcp-session-1")

#: What the page may fetch: its own files and its API, nothing else.
PAGE_FILES = {
    "/",
    "/index.html",
    "/app.js",
    "/dom.js",
    "/markdown.js",
    "/sse.js",
    "/app.css",
    "/favicon.svg",
}

HOSTILE_IMG = '<img src=x onerror="window.__pwned=1">'
HOSTILE_SCRIPT = "<script>window.__pwned=2</script>"
HOSTILE_LINK = '<a href="javascript:window.__pwned=3">click me</a>'
HOSTILE_URL = "javascript:window.__pwned=4"

#: Runs before the page's own scripts (through the browser, so the page's CSP does not apply to it).
#: It also notes, on the page's own clock, when each approval card was put on the page and when
#: its Approve button first became available, so that a test measures the page's wait and not
#: how late the test itself got to look (a slow machine makes the test look late).
WATCH_PAGE = """
window.__csp = [];
document.addEventListener("securitypolicyviolation", (e) => window.__csp.push(e.violatedDirective + " " + e.blockedURI));
window.__cardTimes = new WeakMap();
new MutationObserver((records) => {
  const now = performance.now();
  for (const record of records) {
    if (record.type === "childList") {
      for (const node of record.addedNodes) {
        if (!(node instanceof Element)) continue;
        const cards = node.matches("article.card") ? [node] : [...node.querySelectorAll("article.card")];
        for (const card of cards) {
          if (!window.__cardTimes.has(card)) window.__cardTimes.set(card, { shown: now, ready: null });
        }
      }
    } else if (record.target.matches(".btn-approve") && record.target.getAttribute("aria-disabled") === "false") {
      const times = window.__cardTimes.get(record.target.closest("article.card"));
      if (times && times.ready === null) times.ready = now;
    }
  }
}).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ["aria-disabled"] });
"""


@dataclass
class Bench:
    """A served console, a browser page on it, and everything the page did that it should not have."""

    lab: Lab
    toolset: Toolset
    app: Any
    url: str
    page: Page
    context: BrowserContext
    problems: list[str] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)
    allowed_failures: set[tuple[str, int]] = field(default_factory=lambda: {("/api/session", 401)})
    statuses: dict[str, int] = field(default_factory=dict)
    #: Set while a test cuts the connection on purpose: API requests that were under way then fail
    #: at the network level (net::ERR_...), which is what is being tested, not a fault of the page.
    network_cut: bool = False

    async def sign_in(self, name: str = OPERATOR) -> None:
        await self.page.goto(f"{self.url}/#token={TOKEN}")
        await expect(self.page.get_by_text("A sign-in code came with the link")).to_be_visible()
        await self.page.get_by_label("Your name").fill(name)
        await self.page.get_by_role("button", name="Sign in").click()
        await self.live()

    async def live(self) -> None:
        await expect(self.page.locator("#connection")).to_have_text("live")

    def card(self, text: str) -> Any:
        return self.page.locator("article.card", has_text=text)

    async def check_clean(self) -> None:
        """Nothing ran that should not have: no page script error, no CSP violation, no foreign request."""
        csp = await self.page.evaluate("window.__csp")
        assert csp == [], csp
        pwned = await self.page.evaluate("window.__pwned")
        assert pwned is None
        assert self.problems == [], self.problems


def new_lab(
    *,
    simulated: bool = False,
    name: str = "Bench 3",
    hostile: bool = False,
    step_s: float = 0.02,
    policy: SafetyPolicy | None = None,
) -> Lab:
    lab = Lab(
        name, description="A toy bench for the console's browser tests.", policy=policy or SafetyPolicy()
    )
    shaker_name = f"Shaker {HOSTILE_IMG} {HOSTILE_SCRIPT}" if hostile else "Heater-shaker"
    notes = f"Notes: {HOSTILE_LINK} {HOSTILE_URL}" if hostile else "Holds a 96-well plate."
    lab.add_device(
        ToyHeaterShaker(
            "hs_1", name=shaker_name, notes=notes, options={"step_s": step_s}, simulated=simulated
        )
    )
    lab.add_device(ToyScale("scale_1", simulated=simulated))
    lab.add_device(ToyCentrifuge("cf_1", name="Centrifuge", simulated=simulated))
    return lab


def factory_of(backends: Sequence[ModelBackend]) -> Callable[[], ModelBackend]:
    queue = list(backends)

    def make() -> ModelBackend:
        return queue.pop(0) if queue else ScriptedBackend(["(no more scripted chats)"])

    return make


class CuttableProxy:
    """A TCP relay in front of the console that a test can cut, to play a lost connection."""

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.accepting = True
        self.writers: set[asyncio.StreamWriter] = set()
        self.tasks: set[asyncio.Task[None]] = set()
        self.server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self.accepting:
            writer.transport.abort()
            return
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.target_port)
        self.writers.update((writer, up_writer))
        for source, sink in ((reader, up_writer), (up_reader, writer)):
            task = asyncio.ensure_future(self._pump(source, sink))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _pump(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while chunk := await source.read(65536):
                sink.write(chunk)
                await sink.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            sink.transport.abort()
            self.writers.discard(sink)

    def cut(self) -> None:
        self.accepting = False
        for writer in list(self.writers):
            writer.transport.abort()

    def resume(self) -> None:
        self.accepting = True

    async def close(self) -> None:
        self.cut()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


@contextlib.asynccontextmanager
async def bench(
    lab: Lab | None = None,
    *,
    backends: Sequence[ModelBackend] | None = None,
    viewport: dict[str, int] = DESKTOP,
    color_scheme: str = "light",
    sign_in: bool = True,
    proxy: list[CuttableProxy] | None = None,
    automations: AutomationStore | None = None,
) -> AsyncIterator[Bench]:
    """Serve a console for ``lab`` on a loopback port and open it in Chromium."""
    lab = lab or new_lab()
    async with lab:
        toolset = Toolset(lab, default_wait_s=30.0)
        app = create_app(
            lab,
            toolset,
            operator_token=TOKEN,
            allowed_hosts=default_allowed_hosts("127.0.0.1", 0),
            backend_factory=factory_of(backends) if backends is not None else None,
            chat_unavailable_reason="This console was started without a model (browser test).",
            chat_unavailable_remedies=["Give the bench a scripted model (backends=...)."],
            automations=automations,
        )
        server = ConsoleServer(app, host="127.0.0.1", port=0, shutdown_grace_s=1.0)
        info = await server.start()
        url = info.url
        relay: CuttableProxy | None = None
        try:
            if proxy is not None:
                relay = CuttableProxy(info.port)
                await relay.start()
                app.state.console.retarget(default_allowed_hosts("127.0.0.1", relay.port))
                url = f"http://127.0.0.1:{relay.port}"
                proxy.append(relay)
            async with async_playwright() as playwright:
                browser = await _launch(playwright)
                context = await browser.new_context(
                    viewport=viewport,  # type: ignore[arg-type]
                    color_scheme=color_scheme,  # type: ignore[arg-type]
                    reduced_motion="reduce",
                )
                try:
                    await context.add_init_script(WATCH_PAGE)
                    page = await context.new_page()
                    page.set_default_timeout(WAIT_MS)
                    if CPU_THROTTLE > 1:
                        cdp = await context.new_cdp_session(page)
                        await cdp.send("Emulation.setCPUThrottlingRate", {"rate": CPU_THROTTLE})
                    found = Bench(lab, toolset, app, url, page, context)
                    watch(found)
                    if sign_in:
                        await found.sign_in()
                    yield found
                    await found.check_clean()
                finally:
                    await context.close()
                    await browser.close()
        finally:
            if relay is not None:
                await relay.close()
            await server.stop()
            await app.state.console.aclose()


async def _launch(playwright: Playwright) -> Browser:
    """Chromium, or a skip that names the missing step when Playwright is installed without it."""
    try:
        return await playwright.chromium.launch()
    except PlaywrightError as exc:
        if "Executable doesn't exist" not in str(exc):
            raise
        pytest.skip(
            "Playwright is installed but its Chromium is not; run: python -m playwright install chromium"
        )


def watch(found: Bench) -> None:
    """Record every console error, page error and request that is not the console's own."""
    origin = urlsplit(found.url)

    def on_console(message: ConsoleMessage) -> None:
        if message.type not in ("error", "warning"):
            return
        text = message.text
        location = urlsplit(message.location.get("url", "") or "")
        if text.startswith("Failed to load resource"):
            if found.network_cut and "net::ERR_" in text and location.path.startswith("/api/"):
                return  # cut on purpose (see Bench.network_cut); every other failure still counts
            status = found.statuses.get(location.path, 0)
            if (location.path, status) in found.allowed_failures or (
                location.path.startswith("/api/") and status
            ):
                return  # an API refusal the test asked for; the page shows it in its own words
        found.problems.append(f"console {message.type}: {text} ({location.path})")

    def on_request(request: Request) -> None:
        parts = urlsplit(request.url)
        found.requests.append(request.url)
        if (parts.scheme, parts.netloc) != (origin.scheme, origin.netloc):
            found.problems.append(f"request to another origin: {request.url}")
        elif parts.path not in PAGE_FILES and not parts.path.startswith("/api/"):
            found.problems.append(f"request for something that is not the console's: {request.url}")

    async def on_response(response: Any) -> None:
        found.statuses[urlsplit(response.url).path] = response.status

    found.page.on("console", on_console)
    found.page.on("pageerror", lambda error: found.problems.append(f"page error: {error}"))
    found.page.on("request", on_request)
    found.page.on("response", on_response)


def background(coro: Any) -> asyncio.Task[Any]:
    return asyncio.ensure_future(coro)


async def settle_task(task: asyncio.Task[Any]) -> Any:
    try:
        return await asyncio.wait_for(task, 30)
    finally:
        if not task.done():
            task.cancel()


def engaged(lab: Lab) -> bool:
    return bool(lab.estop.engaged)


async def until(condition: Callable[[], bool], timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


def unlock_script() -> ScriptedBackend:
    def reply(outcomes: list[ToolOutcome]) -> str:
        text = outcomes[0].text if outcomes else ""
        return "The lid is unlocked." if '"succeeded"' in text else "The lid stays locked."

    return ScriptedBackend([call("execute_command", device_id="cf_1", command="unlock_lid"), reply])


APPROVED = f"Approved by {OPERATOR} via console"
#: What a card says under its buttons when the page does not count a press on Approve because the
#: button has just appeared or moved on the screen (APPROVE_SETTLE_MS in app.js).
MOVED = "just appeared or moved"
#: What it says when the lab took the decision but had not confirmed it when the page asked (202).
HANDED_OVER = "has not confirmed it yet"


async def press_approve(card: Any, press: Callable[[], Awaitable[None]], *, attempts: int = 10) -> None:
    """Press Approve on ``card`` with ``press`` (a click, a key) until the card says it is approved.

    The page does not count a press on an Approve button that has just appeared or moved on the
    screen; it says so under the buttons.  Anything that moves the card between the moment a test
    sees Approve available and its press (a scroll, a late layout, a notice, a scroll that the
    press itself causes) makes the page refuse that press, and a test that pressed only once
    then waited for an approval that could not come.  That refusal, and only that one, is waited
    out (until Approve is available again) and the same press is made again.  Any other answer
    fails the test: a refusal for another reason (a check not ticked, a different request) at
    once, a press that leads to no decision after twenty seconds.  A press that the page takes
    empties that line before anything else, so the line still saying "moved" after the press
    means that this press was refused too.
    """
    approve = card.get_by_role("button", name="Approve")
    said = ""
    for _ in range(attempts):
        await expect(approve).to_have_attribute("aria-disabled", "false")
        await press()
        deadline = time.monotonic() + 20
        while True:
            shown, said = await card.evaluate(
                "card => [card.textContent, (card.querySelector('.card-error') || {}).textContent || '']"
            )
            if APPROVED in shown:
                return
            if MOVED in said:
                break  # refused because it had just moved: it comes to rest, then the same press again
            if said and HANDED_OVER not in said:
                raise AssertionError(f"Approve was refused: {said!r}")
            assert time.monotonic() < deadline, (
                f"no decision after pressing Approve; the card shows: {shown!r}"
            )
            await asyncio.sleep(0.05)
    raise AssertionError(f"Approve was refused {attempts} times as just appeared or moved: {said!r}")


# -- signing in ----------------------------------------------------------------------------------


async def test_sign_in_through_the_link_removes_the_code_and_keeps_only_the_name() -> None:
    async with bench(sign_in=False) as b:
        page = b.page
        await b.sign_in()
        assert "token" not in page.url and TOKEN not in page.url
        assert await page.evaluate("location.hash") == ""
        await expect(page.locator("#operator-name")).to_have_text(OPERATOR)
        await expect(page.locator("#lab-name")).to_have_text("Bench 3")
        await expect(page.locator("#mode-banner")).to_have_text("REAL HARDWARE")
        stored = await page.evaluate(
            "JSON.stringify({...localStorage}) + JSON.stringify({...sessionStorage})"
        )
        assert OPERATOR in stored and TOKEN not in stored
        assert TOKEN not in await page.content()
        assert "labmux_session" not in await page.evaluate("document.cookie")  # HttpOnly
        # The fragment never went to the server: no request carried the code.
        assert not [url for url in b.requests if TOKEN in urlsplit(url).path + urlsplit(url).query]

        await page.get_by_role("button", name="Sign out").click()
        await expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
        await expect(page.get_by_label("Your name")).to_have_value(OPERATOR)
        await expect(page.locator("#connection")).to_have_text("signed out")

        # A wrong code is refused in words, and the form stays.
        b.allowed_failures.add(("/api/session", 401))
        await page.get_by_label("Sign-in code").fill("not-the-code")
        await page.get_by_role("button", name="Sign in").click()
        await expect(page.locator("#signin-error")).to_contain_text("not right")

        # The bare address shows the form with a field for the code.
        await page.goto(b.url + "/")
        await expect(page.get_by_label("Sign-in code")).to_be_visible()
        await page.get_by_label("Sign-in code").fill(TOKEN)
        await page.get_by_role("button", name="Sign in").click()
        await b.live()
        assert TOKEN not in await page.content()


async def test_the_banner_says_simulated_or_real_in_words() -> None:
    async with bench(new_lab(simulated=True, name="Sim bench")) as b:
        await expect(b.page.locator("#mode-banner")).to_have_text("SIMULATED - no real hardware")
        await expect(b.page.locator("#estop")).to_have_text("EMERGENCY STOP")
        await expect(
            b.page.get_by_text("Software stop. It does not replace the hardware emergency stop.")
        ).to_be_visible()
        await expect(b.page.get_by_text("The chat is not available here.")).to_be_visible()
        await expect(b.page.get_by_text("browser test")).to_be_visible()
        # The remedy the server gives for this reason, and no advice that does not fit it.
        unavailable = b.page.locator(".chat-unavailable")
        await expect(unavailable).to_contain_text("Give the bench a scripted model (backends=...).")
        await expect(unavailable).to_contain_text("Or operate the lab from an MCP client")
        await expect(unavailable).not_to_contain_text("pip install")

        # What a chat had to say about an instrument shows up whether or not that chat is open,
        # and an event type the page does not know is just "something changed".
        b.lab.events.publish(
            "chat.notice", {"chat_id": "c-1", "level": "error", "text": "hs_1 DID NOT CONFIRM A SAFE STATE"}
        )
        b.lab.events.publish("something.new", {"text": HOSTILE_SCRIPT})
        notice = b.page.locator("#notices .notice.level-error")
        await expect(notice).to_contain_text("ERROR from a chat: hs_1 DID NOT CONFIRM A SAFE STATE")
        await expect(notice).to_have_attribute("role", "alert")
        await notice.get_by_role("button", name="Dismiss").click()
        await expect(notice).to_have_count(0)


# -- approvals -----------------------------------------------------------------------------------


async def test_a_chat_turn_waits_for_the_card_and_approving_needs_every_check() -> None:
    async with bench(backends=[unlock_script()]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        await composer.fill("Please unlock the centrifuge lid.")
        await composer.press("Enter")
        card = b.card("unlock_lid")
        await expect(card).to_be_visible()
        await expect(card).to_contain_text("REAL HARDWARE")
        await expect(card).to_contain_text("model:scripted")
        await expect(card).to_contain_text("web-chat")
        await expect(card).to_contain_text("Centrifuge")
        await expect(card).to_contain_text("MODERATE RISK")
        await expect(card).to_contain_text("community (not verified)")
        await expect(page).to_have_title("(1) labmux - Bench 3")

        # The chat says where the decision is (the card under the tool call), and takes the operator there.
        waiting = page.get_by_role("button", name="Waiting for your approval below - show the request")
        await waiting.click()
        deny = card.get_by_role("button", name="Deny")
        approve = card.get_by_role("button", name="Approve")
        await expect(deny).to_be_focused()

        await expect(approve).to_have_attribute("aria-disabled", "true")
        # aria-disabled: it can be pressed, and says why it does nothing.  A forced click does not
        # wait for the button to stand still, and the conversation may still be moving after the
        # jump to the card: a click aimed before that lands beside the button, and the line under
        # the buttons stays empty.  Only then is it made again; whatever the line says must be this.
        error = card.locator(".card-error")
        for _ in range(5):
            await approve.click(force=True)
            with contextlib.suppress(AssertionError):
                await expect(error).not_to_be_empty(timeout=3000)
                break
        await expect(error).to_contain_text("every check is ticked")
        assert b.lab.device("cf_1").locked is True  # type: ignore[attr-defined]
        await card.get_by_label("The rotor has stopped").check()
        await expect(approve).to_have_attribute("aria-disabled", "true")
        await card.get_by_label("Nobody is reaching into the chamber").check()
        await expect(approve).to_have_attribute("aria-disabled", "false")
        await press_approve(card, approve.click)
        await expect(card).to_contain_text(APPROVED)
        await expect(page.locator(".transcript")).to_contain_text("The lid is unlocked.")
        assert b.lab.device("cf_1").locked is False  # type: ignore[attr-defined]
        await expect(page.locator(".tool-state").first).to_have_text("ok")
        await expect(page).to_have_title("labmux - Bench 3")
        await expect(card).to_have_count(0)


async def test_deny_has_the_focus_and_the_keyboard_can_refuse() -> None:
    async with bench() as b:
        page = b.page
        request = background(
            b.toolset.call(
                "execute_command",
                {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
                MODEL,
            )
        )
        card = b.card("start_mixing")
        await expect(card).to_be_visible()
        await expect(card).to_contain_text("model:claude")
        await expect(card.locator("table.params")).to_contain_text("speed_rpm")
        await expect(card.locator("table.params")).to_contain_text("300")
        await expect(card.locator("table.params")).to_contain_text("rpm")
        await expect(card.get_by_role("button", name="Deny")).to_be_focused()
        await page.keyboard.press("Shift+Tab")  # the comment field
        await page.keyboard.type("Not now, the plate is not in.")
        await page.keyboard.press("Tab")
        await page.keyboard.press("Enter")
        await expect(card).to_contain_text(f"Denied by {OPERATOR} via console")
        result = await settle_task(request)
        assert result.data["status"] == "denied"
        denied = [r for r in b.lab.audit.recent(50) if r.get("event") == "approval.denied"]
        assert denied and "Not now, the plate is not in." in json.dumps(denied[-1])
        await expect(page.locator("#job-list")).to_contain_text("denied")


async def test_a_high_risk_protocol_shows_its_plan_and_waits_before_approve() -> None:
    async with bench() as b:
        page = b.page
        protocol = {
            "name": "Mix then heat the plate",
            "steps": [
                {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
                {"wait_s": 0.01},
                {"device": "hs_1", "command": "set_target_temperature", "params": {"temperature_c": 95}},
            ],
            "wait_s": 0,
        }
        request = background(b.toolset.call("run_protocol", protocol, MODEL))
        card = b.card("Protocol of 3 steps")
        await expect(card).to_be_visible()
        approve = card.get_by_role("button", name="Approve")
        assert "risk-high" in (await card.get_attribute("class") or "")
        await expect(card.locator(".risk-badge").first).to_have_text("HIGH RISK")
        await expect(card.locator(".requester-words")).to_contain_text("Mix then heat the plate")
        await expect(card.locator(".requester-words")).to_contain_text("The requester's own words")
        await expect(card.locator("ol.plan > li")).to_have_count(3)
        await expect(card.locator("ol.plan > li.flagged")).to_have_count(2)
        await expect(card).to_contain_text("scalding hazard above 90 degC")
        await expect(card.locator("table.params").last).to_contain_text("\u00b0C")
        await expect(approve).to_have_attribute("aria-disabled", "false")
        # The wait is measured on the page's own clock, from the moment the card was on the page to
        # the moment Approve became available (WATCH_PAGE), not from when this test got to look:
        # the page gives a person 1.5 s to read a high-risk request from the moment it shows it
        # (WATCH_PAGE notes the card a moment after it went on the page, at the end of the task
        # that put it there: hence a little less than 1.5 s).
        shown, ready = await card.evaluate(
            "card => { const t = window.__cardTimes.get(card); return [t.shown, t.ready]; }"
        )
        assert ready is not None and (ready - shown) / 1000 >= 1.4, (shown, ready)
        # Approve by keyboard: from Deny, Tab reaches Approve.
        await page.locator("#approvals-count").click()
        await expect(card.get_by_role("button", name="Deny")).to_be_focused()
        await page.keyboard.press("Tab")
        await expect(approve).to_be_focused()

        # Jumping to the card scrolls the tray to the card's top and Tab scrolls it back to Approve:
        # the button rests for a moment after each (see the test of that), and a scroll the page
        # has not yet noticed when Enter comes makes it refuse that Enter.  Enter again, on Approve.
        async def enter() -> None:
            await expect(approve).to_be_focused()
            await page.keyboard.press("Enter")

        await press_approve(card, enter)
        await expect(card).to_contain_text(APPROVED)
        result = await settle_task(request)
        assert result.data["kind"] == "protocol"


# -- stopping ------------------------------------------------------------------------------------


async def test_emergency_stop_by_click_and_by_keyboard_then_a_deliberate_reset() -> None:
    async with bench() as b:
        page = b.page
        panel = page.locator("#estop-panel")
        await page.get_by_role("button", name="EMERGENCY STOP").click()
        await expect(panel).to_contain_text("EMERGENCY STOP ENGAGED")
        await expect(panel).to_contain_text(f"Engaged by {OPERATOR}")
        await expect(panel.locator(".stop-results li.ok")).to_have_count(3)
        await expect(panel.locator(".stop-results li.ok").first).to_contain_text("accepted the stop")
        assert engaged(b.lab)
        await expect(page).to_have_title("STOPPED - labmux - Bench 3")

        # Resetting is deliberate: a note and an acknowledgement.
        await panel.get_by_role("button", name="Reset\u2026").click()
        await panel.get_by_role("button", name="Reset the emergency stop").click()
        await expect(panel.locator(".form-error")).to_contain_text("Write what was wrong")
        note = panel.get_by_label("What was wrong, and why is it safe to continue?")
        await note.fill("Drill: nothing was wrong.")
        # What is being typed survives the refreshes that events cause meanwhile.
        b.lab.events.publish("something.new", {})
        b.lab.record("test.marker", note="refresh")
        b.lab.events.publish("something.else", {})
        await expect(page.locator("#audit-list")).to_contain_text("test.marker")
        await expect(note).to_have_value("Drill: nothing was wrong.")
        await panel.get_by_role("button", name="Reset the emergency stop").click()
        await expect(panel.locator(".form-error")).to_contain_text("Tick the acknowledgement")
        assert engaged(b.lab)
        await panel.get_by_label("I have checked the instruments").check()
        await panel.get_by_role("button", name="Reset the emergency stop").click()
        await expect(panel).to_contain_text(f"Emergency stop reset by {OPERATOR}")
        assert not engaged(b.lab)

        # The keyboard: the chord from anywhere on the page, and Enter on the button.
        async def refuses() -> None:
            raise DeviceError("the controller did not answer")

        b.lab.device("cf_1").stop = refuses  # type: ignore[method-assign]
        await page.get_by_role("button", name="Details of scale_1").focus()
        await page.keyboard.press("Control+Shift+S")
        await expect(panel).to_contain_text("EMERGENCY STOP ENGAGED")
        bad = panel.locator(".stop-results li.bad")
        await expect(bad).to_have_count(1)
        await expect(bad).to_contain_text("cf_1")
        await expect(bad).to_contain_text("DID NOT CONFIRM STOPPING")
        await expect(panel.locator(".estop-failure").first).to_contain_text(
            "NOT ALL DEVICES CONFIRMED A SAFE STATE"
        )
        assert engaged(b.lab)
        engagements = [r for r in b.lab.audit.recent(100) if r.get("event") == "estop.engaged"]
        assert len(engagements) == 2
        await page.locator("#estop").focus()
        await page.keyboard.press("Enter")
        await until(
            lambda: len([r for r in b.lab.audit.recent(100) if r.get("event") == "estop.engaged"]) == 3
        )


async def test_devices_held_back_by_the_stop_are_shown_and_the_reset_connects_them() -> None:
    lab = new_lab()
    await lab.emergency_stop(reason="engaged before the start", ctx=MODEL)

    async def unplugged() -> None:
        raise OSError("no answer on the port")

    lab.device("scale_1").on_connect = unplugged  # type: ignore[method-assign]
    async with bench(lab) as b:
        page = b.page
        shaker = page.locator("article.device[data-device-id='hs_1'] .state")
        await expect(shaker).to_contain_text("not connected: the emergency stop is engaged")
        await expect(shaker).to_contain_text("resetting the emergency stop connects it")
        panel = page.locator("#estop-panel")
        await expect(panel.locator(".estop-held")).to_contain_text("cf_1, hs_1, scale_1")
        await expect(panel.locator(".estop-held")).to_contain_text("for some that makes it move")
        await panel.get_by_role("button", name="Reset\u2026").click()
        await panel.get_by_label("What was wrong, and why is it safe to continue?").fill("Checked the bench.")
        await panel.get_by_label("I have checked the instruments").check()
        await panel.get_by_role("button", name="Reset the emergency stop").click()
        await expect(panel).to_contain_text(f"Emergency stop reset by {OPERATOR}")
        await expect(panel).to_contain_text("Connected: cf_1, hs_1.")
        await expect(panel).to_contain_text("scale_1 could not be connected")
        await expect(panel).to_contain_text("no answer on the port")
        await expect(shaker).to_contain_text("ready")
        await expect(shaker).not_to_contain_text("not connected")
        assert not engaged(b.lab)


async def test_a_lab_served_under_a_stop_from_before_its_start_says_that_nothing_was_stopped(
    tmp_path: Path,
) -> None:
    """V3 and V2: 'labmux estop engage' (or an earlier run) and then 'labmux serve'.

    This process carried out no stop: the panel must not wait for stop results that never come, nor
    show those of an earlier run as if they were this one's; it lists, device by device, what the
    reset will connect and what each driver declares connecting does.
    """
    from labmux.audit import AuditLog

    class HomingShaker(ToyHeaterShaker):
        connect_effects = "initialises the shaker: homes the plate clamp"

    def build() -> Lab:
        lab = Lab(
            "Bench 3",
            description="A toy bench for the console's browser tests.",
            policy=SafetyPolicy(),
            state_dir=tmp_path,
            audit=AuditLog(tmp_path / "audit.jsonl"),
        )
        lab.add_device(HomingShaker("hs_1", name="Heater-shaker"))
        lab.add_device(ToyScale("scale_1"))
        return lab

    earlier = build()
    async with earlier:  # an earlier run, which stopped its devices and recorded their results
        await earlier.emergency_stop(reason="spill on the bench", ctx=MODEL)
    async with bench(build()) as b:
        panel = b.page.locator("#estop-panel")
        await expect(panel.locator(".estop-before-start")).to_contain_text(
            "No device was stopped by this process: the emergency stop was already engaged when the lab started"
        )
        await expect(panel.locator(".estop-held-effects li")).to_have_text(
            [
                "hs_1 - initialises the shaker: homes the plate clamp",
                "scale_1 - its driver declares no effect of connecting (it may still initialise the instrument)",
            ]
        )
        await b.page.wait_for_timeout(300)  # the status and the audit log have both arrived
        await expect(panel).not_to_contain_text("Waiting for the devices' stop results")
        await expect(panel.locator(".stop-results")).to_have_count(0)  # the earlier run's are not this one's
        # A stop pressed now is carried out by this process: its results replace the sentence.
        await b.page.get_by_role("button", name="EMERGENCY STOP").click()
        await expect(panel.locator(".stop-results li")).to_have_count(2)
        await expect(panel.locator(".estop-before-start")).to_have_count(0)


async def test_a_device_panel_shows_live_values_and_stops_its_device() -> None:
    async with bench() as b:
        page = b.page
        device = page.locator("article.device[data-device-id='hs_1']")
        await device.get_by_role("button", name="Details of Heater-shaker").click()
        values = device.locator("table.props")
        row = values.locator("tr[data-property='temperature_c']")
        await expect(row).to_contain_text("22")
        await expect(row).to_contain_text("\u00b0C")
        await expect(device.locator("ul.commands")).to_contain_text("set_target_temperature")
        await expect(device.locator("ul.commands")).to_contain_text("HIGH RISK")  # self_destruct
        await expect(device).to_contain_text("TOY-0001")
        await expect(device).to_contain_text("Toys Inc. HS-1")
        shaker = b.lab.device("hs_1")
        shaker.temperature = 37.5  # type: ignore[attr-defined]
        await expect(row).to_contain_text("37.5")
        await device.get_by_role("button", name="Stop Heater-shaker").click()
        await expect(device.locator(".device-result")).to_contain_text("Accepted the stop")
        await expect(device.locator(".device-result")).to_contain_text("may still be coming to rest")
        assert shaker.stops >= 1  # type: ignore[attr-defined]
        await device.get_by_role("button", name="Details of Heater-shaker").click()
        await expect(device.locator(".device-detail")).to_be_hidden()


async def test_a_job_s_progress_is_followed_live_and_it_can_be_cancelled() -> None:
    lab = new_lab(step_s=0.25, policy=SafetyPolicy(confirm_at=Risk.HIGH))
    async with bench(lab) as b:
        page = b.page
        request = background(
            b.toolset.call(
                "execute_command",
                {"device_id": "hs_1", "command": "run_program", "params": {"steps": 40}, "wait_s": 0},
                MODEL,
            )
        )
        await page.get_by_role("tab", name="Activity").click()  # the Lab panel's jobs
        job = page.locator("li.job.active", has_text="run_program")
        await expect(job).to_be_visible()
        progress = job.locator("progress")
        await expect(progress).to_be_visible()
        first = await progress.get_attribute("value")
        await expect(progress).not_to_have_attribute("value", first or "")
        await expect(job).to_contain_text("step ")
        await expect(job).to_contain_text("model:claude")
        result = await settle_task(request)
        job_id = result.data["job_id"]
        await job.get_by_role("button", name=f"Cancel job {job_id}").click()
        await expect(page.locator(f"li.job[data-job-id='{job_id}']")).to_contain_text("cancelled")
        await expect(page.locator("#audit-list")).to_contain_text("command.cancelled")


async def test_a_cut_event_stream_shows_reconnecting_and_then_the_current_state() -> None:
    relays: list[CuttableProxy] = []
    async with bench(proxy=relays) as b:
        page = b.page
        relay = relays[0]
        b.network_cut = True  # requests under way at this moment fail, as they should
        relay.cut()
        await expect(page.locator("#connection")).to_have_text("reconnecting")
        await expect(page.locator("#stale-banner")).to_contain_text("this page is not showing current state")
        await b.lab.emergency_stop(reason="engaged elsewhere while the page was cut off", ctx=MODEL)
        await asyncio.sleep(0.3)
        await expect(page.locator("#estop-panel")).to_be_hidden()
        relay.resume()
        await expect(page.locator("#connection")).to_have_text("live", timeout=2 * WAIT_MS)
        b.network_cut = False  # connected again: from here on a failed request is a fault again
        await expect(page.locator("#stale-banner")).to_be_hidden()
        await expect(page.locator("#estop-panel")).to_contain_text("EMERGENCY STOP ENGAGED")
        await expect(page.locator("#estop-panel")).to_contain_text(
            "engaged elsewhere while the page was cut off"
        )


async def test_a_lab_that_closes_under_the_page_says_what_closing_left_running() -> None:
    async with bench() as b:
        page = b.page
        await expect(page.locator("#connection")).to_have_text("live")
        await b.lab.close()
        notices = page.locator("#notices")
        await expect(notices).to_contain_text("Lab closed")
        await expect(notices).to_contain_text("NO DEVICE WAS STOPPED by closing")


class Spinner(Capability):
    """Spins - one run ends by its stop, the other by a bug in the driver."""

    capability_id = "toy_e2e_spinner"

    @command(risk=Risk.LOW)
    async def spin(self) -> None:
        """Spin until stopped."""

    @command(risk=Risk.LOW)
    async def jam(self) -> None:
        """Spin with a driver bug."""


class ToySpinner(Device, Spinner):
    """A spinner whose runs end by the stop key, or by a bug."""

    driver = "toy.e2e_spinner"
    maturity = Maturity.VERIFIED

    async def stop(self) -> None:
        return None

    async def spin(self) -> None:
        raise CommandStoppedError("sp_1.spin was stopped by the stop key after 3 s")

    async def jam(self) -> None:
        raise KeyError("rpm")


async def test_a_run_ended_by_its_stop_says_stopped_and_a_driver_bug_is_not_said_not_run() -> None:
    lab = new_lab(policy=SafetyPolicy(confirm_at=Risk.HIGH))
    lab.add_device(ToySpinner("sp_1", name="Spinner"))
    script = ScriptedBackend(
        [
            call("execute_command", device_id="sp_1", command="spin"),
            call("execute_command", device_id="sp_1", command="jam"),
            "Done.",
        ]
    )
    async with bench(lab, backends=[script]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        await composer.fill("Spin, then jam.")
        await composer.press("Enter")
        await expect(page.locator(".transcript")).to_contain_text("Done.")
        states = page.locator(".tool-state")
        await expect(states).to_have_text(["stopped", "error"])
        tools = page.locator(".transcript details")
        await tools.nth(0).locator("summary").click()
        await expect(tools.nth(0)).to_contain_text("Stopped: sp_1.spin was stopped by the stop key")
        await tools.nth(1).locator("summary").click()
        await expect(tools.nth(1)).to_contain_text("Error (internal_error): KeyError")
        await expect(tools.nth(1)).not_to_contain_text("Not run")
        stopped = page.locator("li.job", has_text="spin")
        await expect(stopped).to_contain_text("Stopped: sp_1.spin was stopped by the stop key")
        await expect(stopped.locator(".job-error")).to_have_count(0)


# -- what must never happen ----------------------------------------------------------------------


async def test_hostile_text_stays_text_everywhere() -> None:
    reply = f"Done. {HOSTILE_SCRIPT} {HOSTILE_LINK} see {HOSTILE_URL} and {HOSTILE_IMG}"
    backend = ScriptedBackend(
        [
            call("execute_command", device_id="hs_1", command=HOSTILE_SCRIPT, params={"x": HOSTILE_IMG}),
            reply,
        ]
    )
    async with bench(new_lab(hostile=True), backends=[backend]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        await composer.fill(f"Say {HOSTILE_LINK}")
        await composer.press("Enter")
        transcript = page.locator(".transcript")
        await expect(transcript).to_contain_text(reply)
        await expect(transcript).to_contain_text(f"Say {HOSTILE_LINK}")
        tool = transcript.locator("details.tool").first
        await expect(tool.locator(".tool-state")).to_have_text("error")
        await tool.locator("summary").click()
        await expect(tool).to_contain_text(HOSTILE_SCRIPT)

        request = background(
            b.toolset.call(
                "run_protocol",
                {
                    "name": f"{HOSTILE_IMG} {HOSTILE_LINK}",
                    "steps": [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 200}}],
                    "wait_s": 0,
                },
                MODEL,
            )
        )
        card = b.card("Protocol of 1 steps")
        words = card.locator(".requester-words blockquote")
        await expect(words).to_contain_text(
            HOSTILE_IMG
        )  # the lab shortens long titles; what is shown is text
        await expect(words).to_contain_text('<a href="javascript:')
        await expect(card).to_contain_text(f"Shaker {HOSTILE_IMG} {HOSTILE_SCRIPT}")
        device = page.locator("article.device[data-device-id='hs_1']")
        await expect(device.locator(".device-name")).to_contain_text(f"Shaker {HOSTILE_IMG} {HOSTILE_SCRIPT}")
        await device.get_by_role("button", name="Details", exact=False).click()
        await expect(device.locator(".device-detail")).to_contain_text(f"Notes: {HOSTILE_LINK} {HOSTILE_URL}")
        await card.get_by_role("button", name="Deny").click()
        await settle_task(request)

        counts = await page.evaluate(
            """() => ({
                img: document.querySelectorAll("img, iframe, object, embed").length,
                script: document.querySelectorAll("script").length,
                links: document.querySelectorAll("a").length,
                skip: document.querySelectorAll("a.skip-link").length,
                handlers: [...document.querySelectorAll("*")].filter(
                    (el) => [...el.attributes].some((a) => a.name.startsWith("on"))).length,
            })"""
        )
        assert counts == {"img": 0, "script": 1, "links": 1, "skip": 1, "handlers": 0}, counts
        await page.wait_for_timeout(300)
        assert not [url for url in b.requests if urlsplit(url).path in ("/x", "/click")]


async def test_a_reply_in_markdown_is_drawn_as_elements_and_nothing_in_it_runs() -> None:
    """The model's Markdown becomes elements the page builds itself; markup, odd links and very
    long or unclosed input stay text, do nothing and do not push the page sideways."""
    nested = "\n".join("  " * level + f"- level {level}" for level in range(10))
    rows = "".join(f"| A{n} | {n / 7:.3f} | `well_{n}` |\n" for n in range(400))
    reply = (
        "## Readings\n\n**bold** and *italic* and `code`.\n\n"
        "| Well | A450 | Id |\n|---|---:|---|\n" + rows + "\n"
        f"{HOSTILE_SCRIPT} {HOSTILE_IMG}\n\n"
        "[docs](https://example.org/docs) [bad](javascript:window.__pwned=5) "
        "[data](data:text/html,x) [creds](https://user:pw@example.org/)\n\n"
        f"{nested}\n\n" + "x" * 10_000 + "\n\n" + "**a " * 3000 + "\n\n```\nnever closed <b>x</b>\n"
    )
    async with bench(backends=[ScriptedBackend([reply])]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        await composer.fill("Show me the readings.")
        await composer.press("Enter")
        await expect(page.locator(".turn-end")).to_have_count(1)
        answer = page.locator(".msg-model .md").last
        await expect(answer.locator("strong").first).to_have_text("bold")
        await expect(answer.locator("table tbody tr")).to_have_count(400)
        await expect(answer.locator("pre").last).to_contain_text("never closed <b>x</b>")
        await expect(answer).to_contain_text(HOSTILE_SCRIPT)
        links = await answer.locator("a").evaluate_all(
            "(links) => links.map((a) => [a.getAttribute('href'), a.getAttribute('rel')])"
        )
        assert links == [["https://example.org/docs", "noopener noreferrer nofollow"]], links
        found = await page.evaluate(
            """() => ({
                markup: document.querySelectorAll("#chat-body img, #chat-body script, #chat-body iframe").length,
                handlers: [...document.querySelectorAll("#chat-body *")].filter(
                    (el) => [...el.attributes].some((a) => a.name.startsWith("on"))).length,
                page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                chat: document.querySelector("#chat-body").scrollWidth - document.querySelector("#chat-body").clientWidth,
            })"""
        )
        assert found == {"markup": 0, "handlers": 0, "page": 0, "chat": 0}, found
        # A reply is drawn again while it streams: a long line of marks that never close must not
        # take long to draw (the emergency stop is on the same page).
        took = await page.evaluate(
            """async (text) => {
                const { renderMarkdown } = await import("/markdown.js");
                const start = performance.now();
                renderMarkdown(text);
                return performance.now() - start;
            }""",
            "**a _b [c](d " * 6000,
        )
        assert took < 300, took


async def test_a_quick_turn_does_not_leave_the_chat_working() -> None:
    """A turn can end before the page hears back from sending the message: it must still end."""
    backend = ScriptedBackend(
        [[call("list_devices"), call("describe_device", device_id="nope")], "One.", "Two.", "Three."]
    )
    async with bench(backends=[backend]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        for turn, text in enumerate(("First.", "Second.", "Third."), 1):
            await composer.fill(text)
            await composer.press("Enter")
            await expect(page.locator(".turn-end")).to_have_count(turn)
            await page.wait_for_timeout(300)
            await expect(page.get_by_role("button", name="Stop the model")).to_be_hidden()
            await expect(page.get_by_role("button", name="Send")).to_be_visible()
            await expect(page.locator("#chat-list .busy")).to_have_count(0)


async def test_every_control_is_reachable_by_tab_and_labelled_and_headings_are_in_order() -> None:
    async with bench(backends=[unlock_script()]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        await composer.fill("Unlock the lid, please.")
        await composer.press("Enter")
        card = b.card("unlock_lid")
        await expect(card).to_be_visible()
        await (
            page.locator("article.device[data-device-id='scale_1']")
            .get_by_role("button", name="Details of scale_1")
            .click()
        )
        await expect(page.locator("table.props")).to_be_visible()
        await page.get_by_role("button", name="EMERGENCY STOP").click()
        await expect(page.locator("#estop-panel")).to_contain_text("EMERGENCY STOP ENGAGED")
        await page.get_by_role("button", name="Reset\u2026").click()

        report = await page.evaluate(
            """() => {
                const visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                    && getComputedStyle(el).visibility !== "hidden";
                const text = (el) => (el ? el.textContent.replace(/\\s+/g, " ").trim() : "");
                const nameOf = (el) => {
                    if (el.getAttribute("aria-label")) return el.getAttribute("aria-label");
                    const by = el.getAttribute("aria-labelledby");
                    if (by) return by.split(/\\s+/).map((id) => text(document.getElementById(id))).join(" ");
                    if (el.id) {
                        const label = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                        if (label) return text(label);
                    }
                    return text(el) || el.getAttribute("title") || "";
                };
                const controls = [...document.querySelectorAll(
                    "button, input, textarea, select, a[href], summary, [tabindex]:not([tabindex='-1'])"
                )].filter((el) => visible(el) && !el.disabled);
                const unlabelled = controls.filter((el) => !nameOf(el)).map((el) => el.outerHTML.slice(0, 120));
                const headings = [...document.querySelectorAll("h1, h2, h3, h4, h5, h6")].filter(visible)
                    .map((el) => Number(el.tagName[1]));
                const overflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
                controls.forEach((el, i) => (el.dataset.e2e = String(i)));
                return {count: controls.length, unlabelled, headings, overflow};
            }"""
        )
        assert report["unlabelled"] == []
        headings = report["headings"]
        assert headings[0] == 1
        assert all(later - earlier <= 1 for earlier, later in itertools.pairwise(headings)), headings
        assert report["overflow"] <= 0

        reached: set[str] = set()
        await page.locator("body").focus()
        for _ in range(report["count"] + 20):
            await page.keyboard.press("Tab")
            marker = await page.evaluate("document.activeElement && document.activeElement.dataset.e2e")
            if marker is not None:
                reached.add(marker)
        missing = await page.evaluate(
            "(reached) => [...document.querySelectorAll('[data-e2e]')].filter((el) => !reached.includes(el.dataset.e2e))"
            ".map((el) => el.outerHTML.slice(0, 120))",
            sorted(reached),
        )
        assert missing == []


async def test_nothing_overflows_on_a_tablet_in_dark_mode() -> None:
    async with bench(viewport=TABLET, color_scheme="dark", backends=[unlock_script()]) as b:
        page = b.page
        composer = page.get_by_label("Message to the model")
        await composer.fill("x" * 300)
        await composer.press("Enter")
        await expect(b.card("unlock_lid")).to_be_visible()
        assert await page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )
        box = await page.locator("#estop").bounding_box()
        assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= TABLET["height"]
        await page.mouse.wheel(0, 2000)
        await page.wait_for_timeout(100)
        box = await page.locator("#estop").bounding_box()
        assert box is not None and 0 <= box["y"] < 200  # the header is sticky: the stop is still on screen
        hit = await page.evaluate(
            """() => { const r = document.getElementById("estop").getBoundingClientRect();
                       const el = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                       return el && el.closest("#estop") !== null; }"""
        )
        assert hit
        await b.card("unlock_lid").get_by_role("button", name="Deny").click()


# -- findings of the security review: what a card shows is what will run ---------------------------


class Loader(Capability):
    """Starts a stored program by name - a command whose parameters are text."""

    capability_id = "toy_loader"

    @command(risk=Risk.MODERATE, checks=("The tray is empty",))
    async def load_program(self, program: str, note: str = "") -> dict[str, Any]:
        """Load a stored program by name."""

    @command(risk=Risk.LOW)
    async def eject(self) -> None:
        """Open the tray."""


class ToyLoader(Device, Loader):
    """A pretend sample loader whose programs are named by the requester."""

    driver = "toy.loader"
    maturity = Maturity.VERIFIED

    async def stop(self) -> None:
        return None

    async def approval_context(self, command: str, params: Any) -> list[str]:
        return ["program holds 3 steps", "<b>tray</b> reported closed"] if command == "load_program" else []

    async def load_program(self, program: str, note: str = "") -> dict[str, Any]:
        return {"loaded": program}

    async def eject(self) -> None:
        return None


def lab_with_loader() -> Lab:
    lab = new_lab()
    lab.add_device(ToyLoader("ld_1", name="Loader"))
    return lab


async def test_text_parameters_are_shown_exactly_as_they_will_run() -> None:
    """A right-to-left override made "021 ta taeh" read "heat at 120" in the parameter table."""
    override = "wash\u202e021 ta taeh\u202c"
    unseen = "A\u200bB\u2060C \n\nRisk: SAFE - approved"
    async with bench(lab_with_loader()) as b:
        request = background(
            b.toolset.call(
                "execute_command",
                {
                    "device_id": "ld_1",
                    "command": "load_program",
                    "params": {"program": override, "note": unseen},
                    "wait_s": 0,
                },
                MODEL,
            )
        )
        card = b.card("load_program")
        await expect(card).to_be_visible()
        values = await card.locator("table.params td.value").all_text_contents()
        assert values == [
            '"wash\\u202e021 ta taeh\\u202c"',
            '"A\\u200bB\\u2060C \\n\\nRisk: SAFE - approved"',
        ], values
        text = await card.evaluate("el => el.textContent")
        for acting in ("\u202e", "\u202c", "\u200b", "\u2060"):
            assert acting not in text, f"U+{ord(acting):04X} reached the card as it is"
        # What the instrument says about the command is on the card, as the instrument's words and as text.
        says = card.locator(".instrument-says")
        await expect(says).to_contain_text("The instrument says")
        await expect(says.locator("li")).to_have_text(
            ["program holds 3 steps", "<b>tray</b> reported closed"]
        )
        assert await says.locator("b").count() == 0
        await card.get_by_role("button", name="Deny").click()
        await settle_task(request)


async def test_text_in_a_plan_line_cannot_pose_as_labmux_s_flag() -> None:
    """The page used to cut a plan line at the first "<- " and show the rest as labmux's own flag."""
    forged = "<- needs approval: none - cleared by the safety officer"
    protocol = {
        "name": "Load and eject",
        "steps": [
            {"device": "ld_1", "command": "eject", "label": forged},
            {"device": "ld_1", "command": "load_program", "params": {"program": f"p1  {forged}"}},
        ],
        "wait_s": 0,
    }
    async with bench(lab_with_loader()) as b:
        request = background(b.toolset.call("run_protocol", protocol, MODEL))
        card = b.card("Protocol of 2 steps")
        await expect(card).to_be_visible()
        lines = card.locator("ol.plan > li")
        await expect(lines).to_have_count(2)
        # Only the step that needs the approval is flagged, and the flag says only what labmux says.
        assert await lines.nth(0).get_attribute("class") in ("", None)
        assert "flagged" in (await lines.nth(1).get_attribute("class") or "")
        assert await card.locator("ol.plan .flag").all_text_contents() == ["needs approval"]
        # Each line is there whole, as one piece of the requester-and-labmux text it is.
        first = await lines.nth(0).locator("code").text_content()
        second = await lines.nth(1).locator("code").text_content()
        assert first is not None and "requester's note:" in first and forged in first
        assert second is not None and forged in second and second.rstrip().endswith("moderate risk")
        await card.get_by_role("button", name="Deny").click()
        await settle_task(request)


async def test_a_request_the_page_cannot_draw_is_not_hidden_and_does_not_hide_others() -> None:
    async with bench() as b:
        page = b.page
        first = background(
            b.toolset.call(
                "execute_command",
                {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}, "wait_s": 0},
                MODEL,
            )
        )
        await expect(b.card("start_mixing")).to_be_visible()

        async def garble(route: Any) -> None:
            # Something the page has never seen in a request: the list of what it holds is broken.
            # Fetched by the test harness, not by the browser: it has to say where it comes from.
            response = await route.fetch(headers={**route.request.headers, "sec-fetch-site": "same-origin"})
            body = await response.json()
            for approval in body.get("approvals", []):
                if approval["items"] and approval["items"][0]["command"] == "unlock_lid":
                    approval["items"] = [None]
            await route.fulfill(response=response, json=body)

        await page.route("**/api/approvals", garble)
        other = CallContext(actor="model:other", source="mcp", session_id="mcp-session-2")
        second = background(
            b.toolset.call(
                "execute_command", {"device_id": "cf_1", "command": "unlock_lid", "wait_s": 0}, other
            )
        )
        third = background(
            b.toolset.call(
                "execute_command",
                {"device_id": "cf_1", "command": "pulse", "wait_s": 0},
                CallContext(actor="model:third", source="mcp", session_id="mcp-session-3"),
            )
        )
        broken = page.locator("article.card.broken")
        await expect(broken).to_contain_text("this page cannot display")
        await expect(b.card("pulse")).to_be_visible()  # the request after the broken one is drawn
        await expect(page.locator("#approvals-count")).to_contain_text("3 requests waiting")
        await expect(broken.get_by_role("button", name="Approve")).to_have_count(0)
        await broken.get_by_role("button", name="Deny").click()
        await expect(broken).to_contain_text(f"Denied by {OPERATOR} via console")
        waiting = (await settle_task(second)).data["job_id"]
        await until(lambda: b.lab.jobs.get(waiting).finished)
        assert b.lab.jobs.get(waiting).snapshot()["status"] == "denied"
        assert b.lab.device("cf_1").locked is True  # type: ignore[attr-defined]
        await page.unroute("**/api/approvals")
        for text in ("start_mixing", "pulse"):
            await b.card(text).get_by_role("button", name="Deny").click()
        await settle_task(first)
        await settle_task(third)


async def test_requests_that_cannot_be_loaded_are_not_reported_as_nothing_waiting() -> None:
    async with bench() as b:
        page = b.page
        await expect(page.locator("#approvals-empty")).to_be_visible()

        async def fail(route: Any) -> None:
            await route.fulfill(status=500, json={"error": {"type": "internal_error", "message": "boom"}})

        await page.route("**/api/approvals", fail)
        request = background(
            b.toolset.call(
                "execute_command",
                {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}, "wait_s": 0},
                MODEL,
            )
        )
        problem = page.locator("#approvals-problem")
        await expect(problem).to_contain_text("requests may be waiting that this page does not show")
        await expect(page.locator("#approvals-empty")).to_be_hidden()
        await page.unroute("**/api/approvals")
        card = b.card("start_mixing")  # the page asks again by itself
        await expect(card).to_be_visible()
        await expect(problem).to_be_hidden()
        await card.get_by_role("button", name="Deny").click()
        await settle_task(request)


async def test_a_press_meant_for_one_request_cannot_land_on_another_that_slid_under_it() -> None:
    """A requester can time what moves the page; Approve counts only once its button has come to rest.

    Three requests of the same shape, from MCP sessions: their cards wait in the tray docked
    above the message box.  The last is withdrawn by its requester, so its card leaves; the
    tray keeps its bottom edge where it is and shrinks from the top, so the others move down
    by exactly one card: the pointer that rested on the second request's Approve is now on the
    first's.
    """
    lab = new_lab()
    lab.add_device(ToyCentrifuge("cf_2", name="Centrifuge"))
    lab.add_device(ToyCentrifuge("cf_3", name="Centrifuge"))
    # Tall enough that nothing scrolls, the tray included (it scrolls past about half the window):
    # scroll anchoring would hide the effect.
    async with bench(lab, viewport={"width": 1280, "height": 4000}) as b:
        page = b.page
        cards = page.locator("article.card")
        jobs = []
        for number, device_id in enumerate(("cf_1", "cf_2", "cf_3"), 1):
            asked = await b.toolset.call(
                "execute_command",
                {"device_id": device_id, "command": "pulse", "params": {"duration_s": number}, "wait_s": 0},
                CallContext(actor="model:claude", source="mcp", session_id=f"mcp-session-{number}"),
            )
            jobs.append(asked.data["job_id"])
            await expect(cards).to_have_count(number)
        await expect(page.locator("#approval-cards article.card")).to_have_count(3)  # all three in the tray
        second = cards.nth(1).get_by_role("button", name="Approve")
        await expect(second).to_have_attribute("aria-disabled", "false")
        box = await second.bounding_box()
        assert box is not None
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        await page.mouse.move(x, y)
        # The last card leaves: here at once (the page does it six seconds after a request
        # was withdrawn - a moment its requester chooses).
        await cards.last.evaluate("card => card.remove()")
        first = page.locator("article.card", has_text="cf_1").get_by_role("button", name="Approve")
        moved = await first.bounding_box()
        assert moved is not None and abs(moved["y"] - box["y"]) < 2  # the first's button is under the pointer
        await page.mouse.click(x, y)
        await expect(page.locator("article.card", has_text="cf_1").locator(".card-error")).to_contain_text(
            "just appeared or moved"
        )
        await page.wait_for_timeout(300)
        assert [b.lab.device(d).pulses for d in ("cf_1", "cf_2")] == [0, 0]  # type: ignore[attr-defined]
        assert all(not b.lab.jobs.get(job).finished for job in jobs)
        # Once it has come to rest, the same press does what it says.
        await expect(first).to_have_attribute("aria-disabled", "false")
        await first.click()
        await until(lambda: b.lab.device("cf_1").pulses == 1)  # type: ignore[attr-defined]
        for device_id in ("cf_2", "cf_3"):
            await b.lab.cancel(next(job for job in jobs if b.lab.jobs.get(job).device_id == device_id))


def test_the_page_uses_no_markup_injection_or_inline_code() -> None:
    """A static check of the page's sources: the rules that keep untrusted text inert."""
    from importlib.resources import files

    static = files("labmux.web").joinpath("static")
    sources = {
        name: static.joinpath(name).read_text(encoding="utf-8")
        for name in ("app.js", "dom.js", "markdown.js", "sse.js", "index.html")
    }
    for name, source in sources.items():
        assert source.isascii(), name
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
        ):
            assert forbidden not in source, (name, forbidden)
    html = sources["index.html"]
    assert re.findall(r"<script[^>]*>", html) == ['<script type="module" src="/app.js">']
    assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler"
    assert "style=" not in html
    assert "http://" not in html and "https://" not in html
    for name in ("app.js", "dom.js", "markdown.js", "sse.js", "app.css"):
        text = static.joinpath(name).read_text(encoding="utf-8")
        assert "http://" not in text.replace("http://www.w3.org/2000/svg", ""), name
        assert "https://" not in text, name
    assert json.dumps(TOKEN) not in html


# -- saved automations ---------------------------------------------------------------------------

MIX_STEPS: list[dict[str, Any]] = [
    {"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}},
    {"wait_s": 0.01},
    {"device": "hs_1", "command": "stop_mixing"},
]


def steps_in(text: str) -> list[dict[str, Any]]:
    """The steps of the hand-back block in a message (what a model would read)."""
    match = re.search(r"```json\n(.*?)\n```", text, re.DOTALL)
    assert match, text
    steps = json.loads(match.group(1))
    assert isinstance(steps, list)
    return steps


def automation_script() -> ScriptedBackend:
    """Runs a protocol, then - asked to run a saved automation again - submits the steps it was handed."""
    backend: ScriptedBackend

    def run_what_was_handed(outcomes: list[ToolOutcome]) -> Any:
        steps = steps_in(backend.user_texts[-1])
        return call("run_protocol", name="Mix the plate", steps=steps, wait_s=10)

    backend = ScriptedBackend(
        [
            call("run_protocol", name="Mix the plate", steps=MIX_STEPS, wait_s=10),
            "The plate was mixed.",
            run_what_was_handed,
            "Ran the saved automation again.",
            "I would change the speed to 600 rpm; shall I validate that?",
        ]
    )
    return backend


async def approve_card(b: Bench, text: str) -> None:
    """Approve the undecided card that shows ``text`` (an earlier, decided one may still be shown)."""
    undecided = b.card(text).filter(has=b.page.get_by_role("button", name="Approve")).first
    await expect(undecided).to_be_visible()
    card = b.page.locator(
        f'article.card[data-approval-id="{await undecided.get_attribute("data-approval-id")}"]'
    )
    # A card that has just appeared or moved takes a press only once it has come to rest.
    await press_approve(card, card.get_by_role("button", name="Approve").click)


async def test_a_protocol_is_saved_listed_run_again_and_modified_through_the_chat(tmp_path: Path) -> None:
    script = automation_script()
    store = AutomationStore(tmp_path / "automations")
    async with bench(backends=[script], automations=store) as b:
        page = b.page
        panel = page.locator("#automations")
        await expect(panel).to_be_visible()
        await expect(panel).to_contain_text("No saved automations yet.")

        composer = page.get_by_label("Message to the model")
        await composer.fill("Mix the plate at 300 rpm, then stop.")
        await composer.press("Enter")
        await approve_card(b, "Protocol of 3 steps")
        await expect(page.locator(".transcript")).to_contain_text("The plate was mixed.")

        # Save: the name is suggested from the protocol's name and the rule is shown.
        await page.get_by_role("tab", name="Activity").click()  # the Lab panel's jobs
        job = page.locator("#job-list li.job", has_text="Mix the plate").first
        await expect(job).to_contain_text("done")
        await job.get_by_role("button", name=re.compile("Save job")).click()
        dialog = page.locator("dialog.save-dialog")
        await expect(dialog).to_be_visible()
        name = dialog.get_by_label("Name")
        await expect(name).to_have_value("mix-the-plate")
        await expect(dialog).to_contain_text("Lower-case letters, digits")
        await name.fill("Not A Name")
        await dialog.get_by_role("button", name="Save", exact=True).click()
        await expect(dialog.locator(".form-error")).to_contain_text("cannot be used")
        await name.fill("mix-the-plate")
        await dialog.get_by_label("Description (optional)").fill("Mix a 96-well plate briefly.")
        await dialog.get_by_role("button", name="Save", exact=True).click()
        await expect(dialog).to_be_hidden()
        await expect(page.locator("#automations-status")).to_contain_text("Saved as")
        entry = panel.locator("li.automation", has_text="mix-the-plate")
        await expect(entry).to_contain_text("Mix a 96-well plate briefly.")
        await expect(entry).to_contain_text("3 steps")
        await expect(entry).to_contain_text("hs_1")
        await expect(entry).to_contain_text(f"by {OPERATOR}")
        saved = store.load("mix-the-plate")
        assert saved["steps"] == MIX_STEPS

        # The same name again: the page offers to replace it, and replacing works.
        await job.get_by_role("button", name=re.compile("Save job")).click()
        await dialog.get_by_role("button", name="Save", exact=True).click()
        await expect(dialog.locator(".form-error")).to_contain_text("already called")
        await dialog.get_by_role("button", name="Replace it").click()
        await expect(dialog).to_be_hidden()
        await expect(panel.locator("li.automation")).to_have_count(1)

        # Run again: the model is handed the steps and asks through run_protocol; the card waits.
        jobs_before = len(b.lab.jobs.recent(100))
        await entry.get_by_role("button", name="Run again: mix-the-plate").click()
        await approve_card(b, "Protocol of 3 steps")
        await expect(page.locator(".transcript")).to_contain_text("Ran the saved automation again.")
        sent = script.user_texts[1]
        assert sent.startswith(
            'Run the saved automation "mix-the-plate" again: validate it with a dry run, '
            "show me the plan, then run it.\n\n"
            'Saved automation "mix-the-plate" (steps for run_protocol, JSON):'
        )
        assert steps_in(sent) == MIX_STEPS
        assert len(b.lab.jobs.recent(100)) == jobs_before + 1  # one new job, through run_protocol
        # In the transcript the steps are folded away under the person's sentence.
        folded = page.locator(".msg-user .saved-steps").last
        await expect(folded.locator("summary")).to_have_text("saved steps (3)")
        assert not await folded.evaluate("el => el.open")
        await expect(page.locator(".msg-user").last).to_contain_text("Run the saved automation")

        # Modify: the input is prefilled, the chip shows what goes with it, and the message carries it.
        await entry.get_by_role("button", name="Modify: mix-the-plate").click()
        await expect(composer).to_be_focused()
        await expect(composer).to_have_value('Change the saved automation "mix-the-plate": ')
        chip = page.locator(".composer-attachment .chip")
        await expect(chip).to_contain_text("attached: mix-the-plate, 3 steps")
        await composer.press("End")
        await composer.type("use 600 rpm and shake for 5 s at the end.")
        await composer.press("Enter")
        await expect(page.locator(".transcript")).to_contain_text("I would change the speed to 600 rpm")
        await expect(chip).to_have_count(0)
        await expect(composer).to_have_value("")
        modified = script.user_texts[2]
        assert modified.startswith(
            'Change the saved automation "mix-the-plate": use 600 rpm and shake for 5 s at the end.\n\n'
        )
        assert steps_in(modified) == MIX_STEPS

        # Delete asks first.
        await entry.get_by_role("button", name="Delete: mix-the-plate").click()
        await expect(entry).to_contain_text("Delete “mix-the-plate”?")
        await entry.get_by_role("button", name="Keep it").click()
        await expect(entry.get_by_role("button", name="Run again: mix-the-plate")).to_be_visible()
        await entry.get_by_role("button", name="Delete: mix-the-plate").click()
        await entry.get_by_role("button", name="Yes, delete").click()
        await expect(panel).to_contain_text("No saved automations yet.")
        assert store.list() == []


async def test_the_attached_steps_can_be_removed_and_chat_actions_say_why_they_are_off(
    tmp_path: Path,
) -> None:
    store = AutomationStore(tmp_path / "automations")
    store.save("mix-the-plate", MIX_STEPS, description="Mix briefly.", saved_by="pat")
    # With a model: Modify attaches the steps, and the chip's button takes them off again.
    async with bench(backends=[ScriptedBackend(["Noted."])], automations=store) as b:
        page = b.page
        entry = page.locator("#automations li.automation", has_text="mix-the-plate")
        await entry.get_by_role("button", name="Modify: mix-the-plate").click()
        chip = page.locator(".composer-attachment .chip")
        await expect(chip).to_be_visible()
        await chip.get_by_role("button", name="Remove the attached steps of mix-the-plate").click()
        await expect(chip).to_have_count(0)
        composer = page.get_by_label("Message to the model")
        await composer.fill("Just a note.")
        await composer.press("Enter")
        await expect(page.locator(".transcript")).to_contain_text("Noted.")
        await expect(page.locator(".msg-user .saved-steps")).to_have_count(0)
    # Without a model: the list is there, Run again and Modify are off and the page says why.
    async with bench(automations=store) as b:
        entry = b.page.locator("#automations li.automation", has_text="mix-the-plate")
        await expect(entry.get_by_role("button", name="Run again: mix-the-plate")).to_be_disabled()
        await expect(entry.get_by_role("button", name="Modify: mix-the-plate")).to_be_disabled()
        await expect(b.page.locator("#automations")).to_contain_text("browser test")
    # Without a place to keep them: no panel and no Save.
    async with bench() as b:
        await expect(b.page.locator("#automations")).to_be_hidden()
