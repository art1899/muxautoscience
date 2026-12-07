"""Inside a Claude viewer the page asks Claude on the viewer's own Claude account; outside one it has no chat.

The viewer is played by a stand-in ``window.claude`` (``stubs/claude_*.js``) and by the viewer-like server,
which sends the viewer's content security policy (connections only to the page's own address).  The page
offers no other way to Claude: no API-key field, no Claude API library, nothing requested elsewhere.
"""

from __future__ import annotations

from typing import Any

import pytest
from playwright.sync_api import expect


def requested_files(run: Any) -> list[str]:
    return run.page.evaluate("performance.getEntriesByType('resource').map((e) => e.name)")


@pytest.mark.parametrize(
    ("stub", "status"),
    [("demo", "Claude: on your Claude account"), ("null", "Claude: not available in this view.")],
)
def test_in_a_viewer(open_page: Any, stub: str, status: str) -> None:
    run = open_page(stub)
    run.sign_in()
    page = run.page
    assert page.evaluate("window.labmuxPage.claudeRoute()") == "account"
    expect(page.locator("#page-claude-status")).to_have_text(status)
    for absent in ("#page-key-button", "#page-key-dialog", "#page-model", "#page-claude-note"):
        expect(page.locator(absent)).to_have_count(0)
    html = page.content()
    assert "vendor/" not in html and "anthropic-sdk" not in html and "API key" not in html
    assert not [url for url in requested_files(run) if "vendor/" in url or "anthropic" in url]
    assert run.errors == []
    # (open_page checks that nothing was requested from any other address.)


def test_outside_a_viewer_there_is_no_chat(open_page: Any) -> None:
    run = open_page(None)
    run.sign_in()
    page = run.page
    assert page.evaluate("window.labmuxPage.claudeRoute()") == "none"
    expect(page.locator("#page-claude-status")).to_have_text("Claude: not available in this view.")
    expect(page.locator("#page-tier")).to_be_hidden()
    expect(page.locator("#page-key-button")).to_have_count(0)
    expect(page.locator("#chat")).to_contain_text("The chat is not available here.")
