"""While Claude is being asked: the reply's "say" shown as it arrives, Stop, and a reply that breaks off.

The viewer's Claude is played by ``stubs/claude_slow.js``, whose reply arrives in pieces over seconds
(``window.__claudeStub.plan``); everything else is the real page and console.
"""

from __future__ import annotations

from typing import Any

from playwright.sync_api import Page, expect
from test_page_demo import send

ASK = "What is on the bench?"
ASKING = "Asking Claude on your Claude account (default tier"
READY = "Claude: on your Claude account"


def wait_for(page: Page, condition: Any, timeout_ms: int = 30_000) -> None:
    waited = 0
    while not condition():
        assert waited < timeout_ms, "timed out"
        page.wait_for_timeout(100)
        waited += 100


def plan(page: Page, steps: str) -> None:
    page.evaluate("() => { window.__claudeStub.plan = " + steps + "; }")


def calls(page: Page) -> list[dict[str, Any]]:
    return list(page.evaluate("window.__claudeStub.calls"))


def open_slow(open_page: Any) -> Any:
    run = open_page("slow")
    run.sign_in()
    expect(run.page.locator("#page-claude-status")).to_have_text(READY)
    return run


def test_the_reply_is_shown_while_it_arrives(open_page: Any) -> None:
    run = open_slow(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    send(page, ASK)
    expect(chat).to_contain_text("PART-ONE", timeout=10_000)
    expect(page.locator("#page-claude-status")).to_contain_text(ASKING)
    assert "PART-TWO" not in chat.inner_text()  # shown before the rest has arrived
    expect(chat).to_contain_text("PART-ONE PART-TWO", timeout=10_000)
    assert "PART-THREE" not in chat.inner_text()
    expect(chat).to_contain_text("PART-ONE PART-TWO PART-THREE", timeout=10_000)
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    expect(page.locator("#page-claude-status")).to_have_text(READY)
    [call] = calls(page)
    assert call["finished"] and not call["aborted"]
    assert run.errors == []


def test_stop_while_claude_is_being_asked(open_page: Any) -> None:
    """Before any text has arrived: the page aborts the viewer's call, and the next message is asked as usual."""
    run = open_slow(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    plan(page, """[[60000, '{"say": "NEVER", "calls": []}']]""")
    send(page, ASK)
    wait_for(page, lambda: len(calls(page)) == 1)
    expect(page.locator("#page-claude-status")).to_contain_text(ASKING)
    page.get_by_role("button", name="Stop the model").click()
    wait_for(page, lambda: calls(page)[0]["aborted"])
    expect(page.locator("#page-claude-status")).to_have_text(READY, timeout=15_000)
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    plan(page, """[[0, '{"say": "AFTER-STOP", "calls": []}']]""")
    send(page, ASK)
    expect(chat).to_contain_text("AFTER-STOP", timeout=30_000)
    assert "NEVER" not in chat.inner_text()
    assert len(calls(page)) == 2
    assert run.errors == []


def test_stop_while_the_reply_arrives(open_page: Any) -> None:
    run = open_slow(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    send(page, ASK)
    expect(chat).to_contain_text("PART-ONE", timeout=10_000)
    page.get_by_role("button", name="Stop the model").click()
    wait_for(page, lambda: calls(page)[0]["aborted"])
    expect(page.locator("#page-claude-status")).to_have_text(READY, timeout=15_000)
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.wait_for_timeout(5500)  # past the time the rest would have arrived
    assert "PART-TWO" not in chat.inner_text() and "PART-THREE" not in chat.inner_text()
    assert len(calls(page)) == 1
    # The next message is asked as usual.
    plan(page, """[[0, '{"say": "AFTER-STOP", "calls": []}']]""")
    send(page, "Go on.")
    expect(chat).to_contain_text("AFTER-STOP", timeout=30_000)
    assert run.errors == []


def test_a_reply_that_breaks_off_while_it_arrives(open_page: Any) -> None:
    """What had arrived is taken back, the chat says what happened, and the page does not ask again by itself."""
    run = open_slow(open_page)
    page = run.page
    chat = page.locator("#chat-body")
    plan(
        page,
        """[[0, '{"say": "PART-ONE '], [1500, {fail: {code: "upstream_error", message: "the stream ended"}}]]""",
    )
    send(page, ASK)
    expect(chat).to_contain_text("PART-ONE", timeout=10_000)
    expect(chat).to_contain_text("Claude could not be reached, or its answer broke off", timeout=30_000)
    expect(chat).to_contain_text("the stream ended")
    expect(chat).to_contain_text("withdrawn")  # what had arrived is taken back
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.wait_for_timeout(1500)
    assert len(calls(page)) == 1
    assert run.errors == []
