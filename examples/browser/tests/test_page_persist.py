"""Stage 5: saved automations outlive a reload (kept in the browser's localStorage), nothing else does."""

from __future__ import annotations

from typing import Any

from playwright.sync_api import expect
from test_page_demo import FIRST_MESSAGE, PROTOCOL_NAME, SAVE_NAME, YES, approve, send


def test_a_saved_automation_comes_back_after_a_reload_and_a_deleted_one_does_not(open_page: Any) -> None:
    run = open_page("demo")
    run.sign_in()
    page = run.page
    chat = page.locator("#chat-body")
    send(page, FIRST_MESSAGE)
    expect(chat).to_contain_text("Shall I run it?", timeout=60_000)
    send(page, YES)
    approve(page, PROTOCOL_NAME)
    expect(chat).to_contain_text("6. Report.", timeout=90_000)
    page.get_by_role("button", name="as an automation").first.click()
    page.locator("#save-name").fill(SAVE_NAME)
    page.locator("dialog.save-dialog").get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#automation-list")).to_contain_text(SAVE_NAME)
    page.locator("#estop").click()  # a state that must NOT survive the reload
    expect(page.locator("#estop-panel")).to_contain_text("ENGAGED", ignore_case=True, timeout=15_000)

    page.reload()
    run.wait_ready()
    run.sign_in()
    expect(page.locator("#automation-list")).to_contain_text(SAVE_NAME)
    expect(page.locator("#automation-list")).to_contain_text("11 steps")
    status = page.evaluate("fetch('/api/status').then(r => r.json())")
    assert status["emergency_stop"]["engaged"] is False  # a fresh bench
    jobs = page.evaluate("fetch('/api/jobs').then(r => r.json())")
    assert jobs["jobs"] == []
    saved = page.evaluate(f"fetch('/api/automations/{SAVE_NAME}').then(r => r.json())")
    assert len(saved["steps"]) == 11 and saved["saved_by"] == "Dr. Rivera"

    page.get_by_role("button", name=f"Delete: {SAVE_NAME}").click()
    page.get_by_role("button", name="Yes, delete").click()
    expect(page.locator("#automation-list")).not_to_contain_text(SAVE_NAME, timeout=15_000)
    page.reload()
    run.wait_ready()
    run.sign_in()
    expect(page.locator("#automations")).to_contain_text("No saved automations yet")
    assert run.errors == []
