"""Start the built page in Chromium and report how the start went.

    python examples/browser/tools/try_boot.py SITE [SCREENSHOT.png] [--plain] [--viewer]

By default the page is served the way the claude.ai viewer serves an artifact (tools/viewer_like_server.py:
its content security policy, only the kinds of file it serves); ``--plain`` serves it as an ordinary website
(the web build on GitHub Pages).  ``--viewer`` puts a stand-in for the viewer's window.claude into the page
(tests/stubs/claude_demo.js).  Any request to api.anthropic.com is stopped in the browser and listed: this
script never talks to the real Claude API.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from playwright.sync_api import Route, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from viewer_like_server import serve  # noqa: E402

args = [a for a in sys.argv[1:] if not a.startswith("--")]
SITE = Path(args[0]).resolve()
SHOT = args[1] if len(args) > 1 else ""
PLAIN = "--plain" in sys.argv
VIEWER = "--viewer" in sys.argv
server = serve(SITE, 0, plain=PLAIN)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_address[1]}/"
with sync_playwright() as pw:
    browser = pw.chromium.launch()
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    stopped: list[str] = []

    def stop(route: Route) -> None:
        """Refuse a request to the Claude API, and note it."""
        stopped.append(f"{route.request.method} {route.request.url}")
        route.abort()

    context.route("https://api.anthropic.com/**", stop)
    if VIEWER:
        context.add_init_script(path=str(HERE.parent / "tests" / "stubs" / "claude_demo.js"))
    page = context.new_page()
    console: list[str] = []
    requests: list[str] = []
    page.on(
        "console",
        lambda m: console.append(f"{m.type}: {m.text[:300]}") if m.type in ("error", "warning") else None,
    )
    page.on("pageerror", lambda e: console.append(f"uncaught: {str(e)[:500]}"))
    page.on(
        "request",
        lambda r: (
            requests.append(r.url) if not r.url.startswith(base) and not r.url.startswith("blob:") else None
        ),
    )
    page.goto(base)
    ok = page.evaluate("() => window.labmuxPage.ready")
    print(
        "served as:",
        "an ordinary website" if PLAIN else "the viewer serves an artifact",
        "| window.claude stand-in:",
        VIEWER,
    )
    print("ready:", ok)
    print(
        "timings:",
        json.dumps({k: round(v) for k, v in page.evaluate("() => window.labmuxPage.timings()").items()}),
    )
    print(
        "steps:",
        page.evaluate(
            "() => [...document.querySelectorAll('#page-boot-steps li')].map(li => li.dataset.step + '=' + (li.dataset.state || '-'))"
        ),
    )
    print("progress:", page.locator("#page-boot-progress").inner_text())
    print("error box:", page.locator("#page-boot-error").inner_text() if not ok else "")
    print("way to Claude:", page.evaluate("() => window.labmuxPage.claudeRoute()"))
    print("footer:", page.locator("#page-claude-status").inner_text())
    note = page.locator("#page-claude-note")
    print("viewer note:", note.inner_text() if note.count() and note.is_visible() else "(not shown)")
    print(
        "key button:",
        page.locator("#page-key-button").count() and page.locator("#page-key-button").is_visible(),
    )
    print("requests to other addresses:", requests)
    print("stopped requests to api.anthropic.com:", stopped)
    print("console:", console[:12])
    if SHOT:
        page.screenshot(path=SHOT)
    browser.close()
server.shutdown()
server.server_close()
