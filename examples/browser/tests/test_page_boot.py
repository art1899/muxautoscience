"""Stage 4: the start overlay, its failure message, the honesty line, and the page in a sandboxed frame."""

from __future__ import annotations

import json
import time
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Route, expect

from conftest import SITE, PageRun, blocked_by_policy, guard_api, watch_outside

HONESTY = (
    "labmux running in your browser: every instrument is simulated, nothing leaves this page except "
    "the chat's messages to Claude, and a reload starts a fresh bench."
)


def test_the_overlay_shows_the_steps_then_gives_way_to_the_console(open_page: Any) -> None:
    run = open_page(wait=False)
    page = run.page
    overlay = page.locator("#page-boot")
    expect(overlay).to_be_visible()
    expect(overlay).to_contain_text("Starting the lab in your browser...")
    expect(overlay).to_contain_text(HONESTY)
    expect(page.locator("#page-boot-steps li")).to_have_count(7)
    run.wait_ready()
    expect(overlay).to_be_hidden()
    states = page.eval_on_selector_all("#page-boot-steps li", "items => items.map(i => i.dataset.state)")
    assert states == ["done"] * 7
    # The progress line counted every byte the manifest lists.
    manifest = json.loads((SITE / "manifest.json").read_text())
    total = sum(size for _path, size in manifest["downloads"]) / 1e6
    assert page.locator("#page-boot-progress").text_content() == f"{total:.1f} of {total:.1f} MB"
    assert page.locator("#page-boot-slow").is_hidden()
    footer = page.locator("#page-footer")
    expect(footer).to_be_visible()
    expect(footer).to_contain_text(HONESTY)
    run.sign_in()
    expect(page.locator("#mode-banner")).to_contain_text("SIMULATED - no real hardware")
    expect(page.locator("#page-footer")).to_contain_text(HONESTY)


def test_python_comes_from_the_pages_own_files_only(open_page: Any) -> None:
    """The viewer blocks every fetch to another host, so the page must not make one (the fixture checks)."""
    run = open_page()
    run.sign_in()
    page = run.page
    assert run.outside == []
    assert run.errors == []
    assert not [line for line in run.console if "Content Security Policy" in line], run.console
    versions = page.evaluate("window.labmuxPage.runtime()")
    assert versions["pyodide"] == "0.29.0" and versions["python"].startswith("3.13")
    # Pyodide installed the packages itself, from the archives the page put back together.
    assert sorted(versions["packages"]) == sorted(
        entry["name"]
        for entry in json.loads((SITE / "pyodide/packages.json").read_text())["lock"]["packages"].values()
    )
    notices = page.locator("#page-footer details.page-notices")
    notices.locator("summary").click()
    assert "Pyodide 0.29.0" in notices.locator("pre").inner_text()


def _failing(site: str, browser: Browser, arrange: Any) -> tuple[BrowserContext, PageRun]:
    context = browser.new_context()
    arrange(context)
    run = PageRun(context.new_page(), site)
    run.page.goto(site + "/index.html")
    return context, run


def test_a_file_of_the_runtime_cannot_be_downloaded(site: str, browser: Browser) -> None:
    context, run = _failing(
        site,
        browser,
        lambda c: c.route("**/pyodide/pyodide.asm.wasm", lambda route: route.fulfill(status=404, body="no")),
    )
    page = run.page
    error = page.locator("#page-boot-error")
    expect(error).to_be_visible(timeout=60_000)
    expect(error).to_contain_text("could not download pyodide/pyodide.asm.wasm (the answer was 404)")
    expect(error).to_contain_text("Reload the page to try again")
    expect(page.locator('#page-boot-steps li[data-step="download"]')).to_have_attribute(
        "data-state", "failed"
    )
    # The console's own page underneath says it cannot reach labmux, as it would for a server that is down.
    expect(page.locator("#notices")).to_contain_text("The console cannot reach labmux", timeout=30_000)
    assert run.errors == [] and run.outside == []
    context.close()


def test_labmux_files_missing(site: str, browser: Browser) -> None:
    context, run = _failing(
        site,
        browser,
        lambda c: c.route("**/python.json", lambda route: route.fulfill(status=404, body="not here")),
    )
    error = run.page.locator("#page-boot-error")
    expect(error).to_be_visible(timeout=120_000)
    expect(error).to_contain_text(
        "The lab could not be started in this page: could not download python.json (the answer was 404)"
    )
    expect(run.page.locator('#page-boot-steps li[data-step="download"]')).to_have_attribute(
        "data-state", "failed"
    )
    context.close()


def test_a_webassembly_module_the_browser_refuses_is_an_error_not_a_silent_wait(
    site: str, browser: Browser
) -> None:
    """Pyodide's loader only warns when its module cannot be started, and then waits for ever."""
    broken = b"\x00asm\x01\x00\x00\x00" + b"\xff" * 64
    manifest = json.loads((SITE / "manifest.json").read_text())
    manifest["downloads"] = [
        [p, len(broken) if p.endswith("pyodide.asm.wasm") else n] for p, n in manifest["downloads"]
    ]

    def arrange(context: BrowserContext) -> None:
        context.route(
            "**/pyodide/pyodide.asm.wasm",
            lambda route: route.fulfill(status=200, content_type="application/wasm", body=broken),
        )
        context.route(
            "**/manifest.json",
            lambda route: route.fulfill(
                status=200, content_type="application/json", body=json.dumps(manifest)
            ),
        )

    context, run = _failing(site, browser, arrange)
    error = run.page.locator("#page-boot-error")
    expect(error).to_be_visible(timeout=60_000)
    expect(error).to_contain_text("this browser could not start Python's WebAssembly module")
    expect(run.page.locator('#page-boot-steps li[data-step="pyodide"]')).to_have_attribute(
        "data-state", "failed"
    )
    context.close()


def test_damaged_files_are_noticed_before_python_sees_them(site: str, browser: Browser) -> None:
    packages = json.loads((SITE / "pyodide/packages.json").read_text(encoding="utf-8"))
    victim = next(a for a in packages["archives"] if a["name"].startswith("six-"))
    victim["files"][0][1] += "# one byte more\n"

    def arrange(context: BrowserContext) -> None:
        context.route(
            "**/pyodide/packages.json",
            lambda route: route.fulfill(
                status=200, content_type="application/json", body=json.dumps(packages)
            ),
        )

    context, run = _failing(site, browser, arrange)
    error = run.page.locator("#page-boot-error")
    expect(error).to_be_visible(timeout=60_000)
    expect(error).to_contain_text("Python's files arrived damaged (six-")
    context.close()


def test_a_step_that_stands_still_says_so(site: str, browser: Browser) -> None:
    # One download is held back for a few seconds (in the page, before the page's own script takes fetch).
    held_back = """
        window.labmuxPageSlowMs = 400;
        const real = window.fetch.bind(window);
        window.fetch = (input, init) =>
          String(input && input.url ? input.url : input).includes("stdlib.json")
            ? new Promise((resolve) => setTimeout(resolve, 4000)).then(() => real(input, init))
            : real(input, init);
    """
    context, run = _failing(site, browser, lambda c: c.add_init_script(held_back))
    page = run.page
    slow = page.locator("#page-boot-slow")
    expect(slow).to_be_visible(timeout=20_000)
    expect(slow).to_contain_text("longer than usual")
    expect(slow).to_contain_text("the connection is slow or has stopped")
    run.wait_ready()
    expect(slow).to_be_hidden()
    assert page.locator("#page-boot-error").is_hidden()
    context.close()


class Framed:
    """The page in an iframe with the given sandbox, in a host page from the same server (as the viewer frames it)."""

    def __init__(self, site: str, browser: Browser, sandbox: str) -> None:
        self.context = browser.new_context(viewport={"width": 1440, "height": 1300})
        self.outside: list[str] = []
        self.refused: list[str] = []
        self.errors: list[str] = []
        self.console: list[str] = []
        watch_outside(self.context, site, self.outside)
        guard_api(self.context, self.refused)

        def host(route: Route) -> None:
            route.fulfill(
                status=200,
                content_type="text/html",
                body=f'<!doctype html><iframe id="f" sandbox="{sandbox}" src="{site}/index.html" '
                'style="width:1400px;height:1250px;border:0"></iframe>',
            )

        self.context.route(site + "/__host.html", host)  # same server: no private-network rule in the way
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("console", lambda message: self.console.append(f"{message.type}: {message.text}"))
        self.page.goto(site + "/__host.html")
        self.frame = self.page.frame_locator("#f")
        expect(self.frame.locator("#page-boot")).to_be_attached(timeout=30_000)
        self.inner = next(f for f in self.page.frames if f.url.endswith("/index.html"))
        self.inner.wait_for_function(
            "window.labmuxPage && document.getElementById('page-boot').hidden", timeout=120_000
        )

    def sign_in(self, name: str = "Dr. Rivera") -> None:
        self.frame.get_by_label("Your name").fill(name)
        self.frame.get_by_role("button", name="Sign in").click()
        expect(self.frame.locator("#connection")).to_have_text("live", timeout=30_000)

    def close(self) -> None:
        self.context.close()
        assert self.errors == [] and self.outside == [] and self.refused == []
        assert blocked_by_policy(self.console) == []


def test_in_the_frame_the_viewer_uses(site: str, browser: Browser) -> None:
    """The real viewer's frame: sandbox="allow-scripts allow-same-origin allow-forms" - a real origin, with storage."""
    framed = Framed(site, browser, "allow-scripts allow-same-origin allow-forms")
    inner = framed.inner
    assert inner.evaluate("origin") == site
    assert (
        inner.evaluate(
            "(() => { localStorage.setItem('probe', 'x'); const v = localStorage.getItem('probe');"
            " localStorage.removeItem('probe'); return v; })()"
        )
        == "x"
    )
    assert inner.evaluate("typeof crypto.subtle.digest") == "function"
    framed.sign_in()
    frame = framed.frame
    expect(frame.locator("#device-list .device")).to_have_count(11)
    frame.locator("#estop").click()
    expect(frame.locator("#estop-panel")).to_contain_text("ENGAGED", ignore_case=True, timeout=15_000)
    frame.get_by_role("button", name="Reset\u2026").click()
    frame.locator("#reset-note").fill("Checked: safe.")
    frame.locator("#reset-ack").check()
    frame.get_by_role("button", name="Reset the emergency stop").click()
    expect(frame.locator("#estop-panel")).not_to_contain_text("ENGAGED", timeout=15_000)
    # Outside a Claude viewer's own window.claude (none here) the artifact build has no chat, and says so.
    expect(frame.locator("#page-claude-status")).to_have_text("Claude: not available in this view.")
    framed.close()


def test_forms_work_in_a_frame_that_blocks_form_submission(site: str, browser: Browser) -> None:
    """Without allow-forms the browser fires no submit event; the page turns presses and Enter into one."""
    framed = Framed(site, browser, "allow-scripts allow-same-origin")
    frame = framed.frame
    framed.sign_in()
    expect(frame.locator("#device-list .device")).to_have_count(11)
    frame.locator("#estop").click()
    expect(frame.locator("#estop-panel")).to_contain_text("ENGAGED", ignore_case=True, timeout=15_000)
    frame.get_by_role("button", name="Reset\u2026").click()
    frame.locator("#reset-note").fill("Checked: safe.")
    frame.locator("#reset-ack").check()
    frame.get_by_role("button", name="Reset the emergency stop").click()
    expect(frame.locator("#estop-panel")).not_to_contain_text("ENGAGED", timeout=15_000)
    frame.get_by_role("button", name="Sign out").click()
    frame.get_by_label("Your name").fill("Ana")
    frame.get_by_label("Your name").press("Enter")
    expect(frame.locator("#operator-name")).to_have_text("Ana", timeout=15_000)
    framed.close()


def test_time_to_usable(open_page: Any) -> None:
    """Measured, not asserted tightly: how long the page takes from a server on this machine."""
    started = time.monotonic()
    run = open_page()
    run.sign_in()
    usable = time.monotonic() - started
    timings = run.page.evaluate("window.labmuxPage.timings()")
    print(f"\nusable after {usable:.1f} s; stages (ms since start): {timings}")
    assert usable < 120
