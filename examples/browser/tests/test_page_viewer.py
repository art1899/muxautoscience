"""Inside a Claude viewer: only the Claude-account way, and the page says in one sentence why there is no API-key way.

The viewer is played by a stand-in ``window.claude`` (``stubs/claude_*.js``) and by the viewer-like server,
which sends the viewer's content security policy (connections only to the page's own address).  A page
inside claude.ai can never contact api.anthropic.com, so the key way must not be offered there - with or
without Claude in the viewer, and in either build.
"""

from __future__ import annotations

from typing import Any

import pytest
from playwright.sync_api import expect

VIEWER_NOTE = "An API key cannot be used here: pages inside claude.ai may not contact any other address."


def requested_files(run: Any) -> list[str]:
    return run.page.evaluate("performance.getEntriesByType('resource').map((e) => e.name)")


@pytest.mark.parametrize(
    ("stub", "status"),
    [("demo", "Claude: on your Claude account"), ("null", "Claude: not available in this view.")],
)
def test_the_artifact_build_in_a_viewer(open_page: Any, stub: str, status: str) -> None:
    run = open_page(stub)
    run.sign_in()
    page = run.page
    assert page.evaluate("window.labmuxPage.claudeRoute()") == "account"
    expect(page.locator("#page-claude-status")).to_have_text(status)
    expect(page.locator("#page-claude-note")).to_have_text(VIEWER_NOTE)
    expect(page.locator("#page-claude-note")).to_be_visible()
    for absent in ("#page-key-button", "#page-key-dialog", "#page-model"):
        expect(page.locator(absent)).to_have_count(0)
    html = page.content()
    assert "vendor/" not in html and "anthropic-sdk" not in html
    assert not [url for url in requested_files(run) if "vendor/" in url or "anthropic" in url]
    assert run.errors == []
    # (open_page checks that nothing was requested from any other address.)


def test_the_web_build_in_a_viewer_offers_no_key_either(open_page: Any) -> None:
    run = open_page("demo", web=True, policy=True)
    run.sign_in()
    page = run.page
    assert page.evaluate("window.labmuxPage.claudeRoute()") == "account"
    expect(page.locator("#page-claude-status")).to_have_text("Claude: on your Claude account")
    expect(page.locator("#page-claude-note")).to_have_text(VIEWER_NOTE)
    expect(page.locator("#page-key-button")).to_be_hidden()
    expect(page.locator("#page-model")).to_be_hidden()
    expect(page.locator("#page-tier")).to_be_visible()
    page.get_by_label("Message to the model").fill("What is on the bench?")
    page.get_by_label("Message to the model").press("Enter")
    expect(page.locator("#chat-body")).to_contain_text("I am the test stand-in", timeout=30_000)
    assert page.evaluate("window.__claudeStub.calls.length") == 1
    assert not [url for url in requested_files(run) if "vendor/" in url]  # the library is never loaded here
    assert run.errors == []


def test_outside_a_viewer_the_artifact_build_has_no_chat_and_no_key_way(open_page: Any) -> None:
    run = open_page(None)
    run.sign_in()
    page = run.page
    assert page.evaluate("window.labmuxPage.claudeRoute()") == "none"
    expect(page.locator("#page-claude-status")).to_have_text("Claude: not available in this view.")
    expect(page.locator("#page-claude-note")).to_be_hidden()
    expect(page.locator("#page-key-button")).to_have_count(0)
    expect(page.locator("#chat")).to_contain_text("The chat is not available here.")
