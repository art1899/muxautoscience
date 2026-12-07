"""What the browser tests share: the build on a server that behaves like the claude.ai viewer, Chromium, stand-ins for Claude.

The build (``site/``) is served by ``tools/viewer_like_server.py`` as the claude.ai viewer serves a published
page: its content security policy - scripts and connections only to the page's own address - and 415 for kinds
of file the viewer does not serve (archives among them).  Every test fails if the page asks any other address
for anything: a request that reaches the network (``PageRun.outside``), and one that the content security policy
stops before it does, which Chromium reports on the console (``PageRun.blocked``) and Playwright never sees as a
request.

``window.claude`` exists only inside a Claude viewer.  The tests inject a stand-in before the page's scripts
run (``tests/stubs/*.js``), or none.

The page never talks to the Claude API.  Under the viewer's policy such a request is stopped in the page and
fails the test as ``PageRun.blocked``; should one reach the network all the same, every context also routes
https://api.anthropic.com/** to a guard that refuses it and makes the test fail.

The labmux source tree comes from ``LABMUX_REPO``, else it is the repository that holds this folder as
``examples/browser/`` (``build.default_repo``).
"""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, Route, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STUBS = HERE / "stubs"
OPERATOR = "Dr. Rivera"
API = "https://api.anthropic.com"

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from build import default_out, default_repo  # noqa: E402
from viewer_like_server import serve  # noqa: E402

REPO = default_repo()
SITE = default_out()


def _build(out: Path) -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "build.py"), "--repo", str(REPO), "--out", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


@pytest.fixture(scope="session")
def site() -> Iterator[str]:
    """The build, served as the viewer would; its base URL."""
    _build(SITE)
    server = serve(SITE, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


class PageRun:
    """One page under test: the Playwright page plus what it reported."""

    def __init__(self, page: Page, site: str = "") -> None:
        self.page = page
        self.errors: list[str] = []
        self.console: list[str] = []
        #: every request the page made to an address that is not its own (there must be none)
        self.outside: list[str] = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.console.append(f"{message.type}: {message.text}"))
        if site:
            watch_outside(page.context, site, self.outside)

    @property
    def blocked(self) -> list[str]:
        """What the content security policy refused (a request to another address stopped before the network)."""
        return blocked_by_policy(self.console)

    def wait_ready(self, timeout_ms: int = 120_000) -> None:
        self.page.wait_for_function(
            "window.labmuxPage && document.getElementById('page-boot').hidden", timeout=timeout_ms
        )

    def sign_in(self, name: str = OPERATOR) -> None:
        from playwright.sync_api import expect

        page = self.page
        expect(page.locator("#signin")).to_be_visible(timeout=120_000)
        page.get_by_label("Your name").fill(name)
        page.get_by_role("button", name="Sign in").click()
        expect(page.locator("#connection")).to_have_text("live", timeout=30_000)


def blocked_by_policy(console: list[str]) -> list[str]:
    """The console lines in which Chromium reports something the content security policy refused."""
    return [line for line in console if "Content Security Policy" in line]


def watch_outside(context: BrowserContext, site: str, seen: list[str]) -> None:
    """Note every request of this context that goes to another address than the site's (or a blob:/data: URL)."""

    def note(request: Any) -> None:
        url = request.url
        if not url.startswith((site + "/", "blob:", "data:", "about:")):
            seen.append(url)

    context.on("request", note)


def guard_api(context: BrowserContext, refused: list[str]) -> None:
    """Refuse every request to the Claude API in this context: the page must never make one."""

    def refuse(route: Route) -> None:
        refused.append(f"{route.request.method} {route.request.url}")
        route.abort("blockedbyclient")

    context.route(API + "/**", refuse)


@pytest.fixture
def open_page(browser: Browser, site: str) -> Iterator[Any]:
    """``open_page(stub=None | "demo" | ..., ...)`` -> a :class:`PageRun` at the site's index.

    ``stub``: the stand-in for the viewer's ``window.claude`` (``tests/stubs/claude_<stub>.js``), or none.
    """
    runs: list[PageRun] = []
    refused: list[str] = []

    def opener(
        stub: str | None = None,
        *,
        path: str = "/index.html",
        storage_state: Any = None,
        wait: bool = True,
        before: Any = None,
    ) -> PageRun:
        context = browser.new_context(viewport={"width": 1440, "height": 1300}, storage_state=storage_state)
        guard_api(context, refused)
        if stub is not None:
            context.add_init_script(path=str(STUBS / f"claude_{stub}.js"))
        if before is not None:
            before(context)
        run = PageRun(context.new_page(), site)
        run.context = context  # type: ignore[attr-defined]
        run.site = site  # type: ignore[attr-defined]
        runs.append(run)
        run.page.set_default_timeout(30_000)
        run.page.goto(site + path)
        if wait:
            run.wait_ready()
        return run

    yield opener
    outside = [url for run in runs for url in run.outside]
    blocked = [line for run in runs for line in run.blocked]
    for run in runs:
        run.context.close()  # type: ignore[attr-defined]
    assert outside == [], f"the page asked other addresses for something: {outside[:5]}"
    assert blocked == [], f"the page asked for something its content security policy refused: {blocked[:5]}"
    assert refused == [], f"the page tried to call the Claude API: {refused[:5]}"
