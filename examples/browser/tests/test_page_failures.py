"""Stage 3: when Claude cannot be asked, the console still works and the chat says why and what to do.

Four ways it happens: no ``window.claude`` at all (the page opened outside a
Claude viewer - also covered in ``test_page_console.py``), ``use("sample")``
resolving ``null``, a host that never answers ``use()``, the viewer declining
consent (``not_granted``: permanent for this view), and ``rate_limited`` (tell
the viewer; never retry by itself).
"""

from __future__ import annotations

from typing import Any

from playwright.sync_api import Page, expect


def send(page: Page, text: str) -> None:
    composer = page.get_by_label("Message to the model")
    composer.fill(text)
    composer.press("Enter")


def estop_still_works(page: Page) -> None:
    page.locator("#estop").click()
    expect(page.locator("#estop-panel")).to_contain_text("ENGAGED", ignore_case=True, timeout=15_000)


def test_no_claude_runtime_at_all(open_page: Any) -> None:
    run = open_page(None)
    run.sign_in()
    expect(run.page.locator("#chat")).to_contain_text("The chat is not available here.")
    assert run.page.evaluate("window.labmuxPage.claudeAvailable()") is False
    estop_still_works(run.page)


def test_use_resolves_null(open_page: Any) -> None:
    run = open_page("null")
    run.sign_in()
    expect(run.page.locator("#chat")).to_contain_text("Claude is not available in this view of the page")
    expect(run.page.locator("#chat")).to_contain_text(
        "click the duplicate button on the top left drop down menu"
    )
    estop_still_works(run.page)


def test_a_host_that_never_answers_is_given_up_on(open_page: Any) -> None:
    run = open_page("silent")
    run.sign_in()
    expect(run.page.locator("#chat")).to_contain_text("The chat is not available here.")
    waited = run.page.evaluate("window.labmuxPage.timings()")
    assert waited["ready"] < 60_000


def test_consent_declined(open_page: Any) -> None:
    run = open_page("not_granted")
    run.sign_in()
    page = run.page
    chat = page.locator("#chat-body")
    send(page, "What is on the bench?")
    expect(chat).to_contain_text("this page is not allowed to use Claude for you", timeout=30_000)
    expect(chat).to_contain_text("reload the page and allow it when you are asked")
    expect(chat).to_contain_text("the devices, approvals, the emergency stop and the jobs")
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    # It is not asked again in this view: a second message gets the same answer without a call.
    send(page, "Please?")
    expect(chat.get_by_text("this page is not allowed to use Claude for you", exact=False)).to_have_count(
        2, timeout=30_000
    )
    assert page.evaluate("window.__claudeStub.calls.length") == 1
    # A new chat is refused with the same reason, by the console's own path (its notice is shown by the
    # composer, outside the conversation itself).
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.get_by_role("button", name="New chat").click()
    expect(page.locator("#chat")).to_contain_text("No new chat:", timeout=15_000)
    expect(page.locator("#chat")).to_contain_text("reload the page and allow it")
    assert page.evaluate("window.__claudeStub.calls.length") == 1
    estop_still_works(page)
    assert run.errors == []


def test_footer_does_not_say_available_after_consent_declined(open_page: Any) -> None:
    """Found by the independent check: the footer went on saying "Claude: available" after not_granted."""
    run = open_page("not_granted")
    run.sign_in()
    page = run.page
    status = page.locator("#page-claude-status")
    expect(status).to_have_text("Claude: on your Claude account")
    send(page, "What is on the bench?")
    expect(page.locator("#chat-body")).to_contain_text(
        "this page is not allowed to use Claude", timeout=30_000
    )
    expect(status).to_have_text(
        "Claude: cannot be asked from this view (not_granted); the chat says why and what to do."
    )
    expect(page.locator("#page-tier")).to_be_hidden()
    assert run.errors == []


def test_rate_limited(open_page: Any) -> None:
    run = open_page("rate_limited")
    run.sign_in()
    page = run.page
    chat = page.locator("#chat-body")
    send(page, "What is on the bench?")
    expect(chat).to_contain_text("too many requests to Claude", timeout=30_000)
    expect(chat).to_contain_text("The page does not try again by itself")
    expect(page.get_by_label("Message to the model")).to_be_enabled(timeout=15_000)
    page.wait_for_timeout(2000)
    assert page.evaluate("window.__claudeStub.calls.length") == 1  # no retry loop
    # The person may try again; that is one more call, and still no loop.
    send(page, "Try again, please.")
    expect(chat.get_by_text("too many requests to Claude", exact=False)).to_have_count(2, timeout=30_000)
    page.wait_for_timeout(1000)
    assert page.evaluate("window.__claudeStub.calls.length") == 2
    estop_still_works(page)
    assert run.errors == []
