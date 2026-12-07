"""What the browser tests share: the two builds on servers that behave like their hosts, Chromium, stand-ins for Claude.

The artifact build (``site/``) is served by ``tools/viewer_like_server.py`` as the claude.ai viewer serves a
published page: its content security policy - scripts and connections only to the page's own address - and
415 for kinds of file the viewer does not serve (archives among them).  The web build (``site-web/``) is
served as an ordinary website (the same server's plain mode), as GitHub Pages would.  Every test fails if
the page asks any other address for anything (``PageRun.outside``) - except, where a test gives the stand-in
for the Claude API, https://api.anthropic.com, which that stand-in answers inside the browser.

``window.claude`` exists only inside a Claude viewer.  The tests inject a stand-in before the page's scripts
run (``tests/stubs/*.js``), or none.

No test calls the real Claude API: every context routes https://api.anthropic.com/** - to the stand-in
(``claude_api_stand_in.py``) where a test asks for it, otherwise to a guard that refuses the request and
makes the test fail.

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
SITE = default_out("artifact")
WEB_SITE = default_out("web")


def _build(target: str, out: Path) -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "build.py"), "--repo", str(REPO), "--target", target, "--out", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def _serving(site: Path, *, plain: bool) -> Iterator[str]:
    server = serve(site, 0, plain=plain)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="session")
def site() -> Iterator[str]:
    """The artifact build, served as the viewer would; its base URL."""
    _build("artifact", SITE)
    yield from _serving(SITE, plain=False)


@pytest.fixture(scope="session")
def web_build() -> Path:
    _build("web", WEB_SITE)
    return WEB_SITE


@pytest.fixture(scope="session")
def web_site(web_build: Path) -> Iterator[str]:
    """The web build, served as an ordinary website (GitHub Pages); its base URL."""
    yield from _serving(web_build, plain=True)


@pytest.fixture(scope="session")
def web_site_with_policy(web_build: Path) -> Iterator[str]:
    """The web build behind the viewer's content security policy (a copy that may not contact the API)."""
    yield from _serving(web_build, plain=False)


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


class PageRun:
    """One page under test: the Playwright page plus what it reported."""

    def __init__(self, page: Page, site: str = "", *, allowed: tuple[str, ...] = ()) -> None:
        self.page = page
        self.errors: list[str] = []
        self.console: list[str] = []
        #: every request the page made to an address that is not its own (there must be none)
        self.outside: list[str] = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("console", lambda message: self.console.append(f"{message.type}: {message.text}"))
        if site:
            watch_outside(page.context, site, self.outside, allowed=allowed)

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


def watch_outside(
    context: BrowserContext, site: str, seen: list[str], *, allowed: tuple[str, ...] = ()
) -> None:
    """Note every request of this context that goes to another address than the site's (or a blob:/data: URL)."""

    def note(request: Any) -> None:
        url = request.url
        if not url.startswith((site + "/", "blob:", "data:", "about:", *allowed)):
            seen.append(url)

    context.on("request", note)


def guard_api(context: BrowserContext, refused: list[str]) -> None:
    """Refuse every request to the Claude API in this context (the tests never call the real one)."""

    def refuse(route: Route) -> None:
        refused.append(f"{route.request.method} {route.request.url}")
        route.abort("blockedbyclient")

    context.route(API + "/**", refuse)


@pytest.fixture
def open_page(browser: Browser, request: pytest.FixtureRequest) -> Iterator[Any]:
    """``open_page(stub=None | "demo" | ..., web=False, api=None, ...)`` -> a :class:`PageRun` at the site's index.

    ``web``: the web build (served as an ordinary website, or with ``policy=True`` behind the viewer's
    content security policy) instead of the artifact build.  ``api``: a
    :class:`claude_api_stand_in.MessagesApiStandIn` that answers https://api.anthropic.com in this context.
    """
    runs: list[PageRun] = []
    refused: list[str] = []

    def opener(
        stub: str | None = None,
        *,
        web: bool = False,
        policy: bool = False,
        api: Any = None,
        path: str = "/index.html",
        storage_state: Any = None,
        wait: bool = True,
        before: Any = None,
    ) -> PageRun:
        if web:
            site = request.getfixturevalue("web_site_with_policy" if policy else "web_site")
        else:
            site = request.getfixturevalue("site")
        context = browser.new_context(viewport={"width": 1440, "height": 1300}, storage_state=storage_state)
        if api is not None:
            api.install(context)
        else:
            guard_api(context, refused)
        if stub is not None:
            context.add_init_script(path=str(STUBS / f"claude_{stub}.js"))
        if before is not None:
            before(context)
        run = PageRun(context.new_page(), site, allowed=(API + "/",) if api is not None else ())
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
    for run in runs:
        run.context.close()  # type: ignore[attr-defined]
    assert outside == [], f"the page asked other addresses for something: {outside[:5]}"
    assert refused == [], f"the page tried to call the Claude API without a stand-in: {refused[:5]}"
