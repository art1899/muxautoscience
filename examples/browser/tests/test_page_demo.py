"""Stage 2: the scripted demonstration scenario through the real console page, a stand-in answering for Claude.

The stand-in for Claude is ``stubs/claude_demo.js`` (window.claude does not exist
outside a Claude viewer); it speaks the page's JSON protocol and is
memoryless, like the real one.  Everything else is real: labmux's agent loop
runs the tools, the approval card is the console's own, the readings come from
the simulated plate reader, and the saved automation is a file in the page's
file system.  The steps and words follow ``examples/demo/rehearse.py``.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

from playwright.sync_api import Page, expect

PROTOCOL_NAME = "Dye dilution series, row A"
SECOND_NAME = "Dye dilution series, row A, 12 wells, shaken"
FIRST_MESSAGE = (
    "Every morning I make a two-fold dilution series of our yellow dye by hand: 100 uL buffer into "
    "A2 to A8 of a 96-well plate, 200 uL dye stock into A1, then 100 uL from each well to the next, "
    "mixing each time. Then I read the absorbance at 450 nm on the plate reader. Can you automate that?"
)
YES = "Yes, run it."
SAVE_NAME = "dye-dilution-row-a"
MODIFY_MESSAGE = (
    "run the series over the whole row, A1 to A12, and shake the plate for 1 minute before reading."
)
OPERATOR = "Dr. Rivera"


def send(page: Page, text: str, *, append: bool = False) -> None:
    composer = page.get_by_label("Message to the model")
    if append:
        composer.press("End")
        composer.type(text)
    else:
        composer.fill(text)
    composer.press("Enter")


def approve(page: Page, title: str) -> None:
    card = page.locator("article.card", has_text=title)
    expect(card).to_be_visible(timeout=30_000)
    card.scroll_into_view_if_needed()
    boxes = card.locator("input[type=checkbox]")
    for index in range(boxes.count()):
        boxes.nth(index).check()
    button = card.get_by_role("button", name="Approve")
    # Mid-window, clear of the sticky header and footer: a button that moves under the pointer
    # rests for a moment by design (the console ignores a press on a button that just moved).
    button.evaluate("b => b.scrollIntoView({block: 'center'})")
    expect(button).to_have_attribute("aria-disabled", "false", timeout=15_000)
    page.wait_for_timeout(800)
    button.click()
    expect(card).to_contain_text(f"Approved by {OPERATOR}", timeout=10_000)


def play_the_demonstration(page: Page) -> None:
    """The scripted demonstration scenario, first message to second report."""
    chat = page.locator("#chat-body")

    # 1. The manual workflow; inventory, plan, dry run, question.
    send(page, FIRST_MESSAGE)
    expect(chat).to_contain_text("Shall I run it?", timeout=60_000)
    expect(chat).to_contain_text("list_devices")
    expect(chat).to_contain_text("describe_device")
    expect(chat).to_contain_text("2. Plan.")
    expect(chat).to_contain_text("The dry run passed")

    # 2. Yes; the console's own approval card; approved by the person.
    send(page, YES)
    approve(page, PROTOCOL_NAME)

    # 3. The run and the report, with the readings from the simulated reader.
    expect(chat).to_contain_text("6. Report.", timeout=90_000)
    expect(chat).to_contain_text("A450 (AU)")
    expect(chat).to_contain_text("A8")
    expect(chat).to_contain_text("hand it back to me.")
    report = chat.inner_text()
    assert "1.796" in report  # the bench's seed: the runbook's reading of A1 at 450 nm

    # 4. Save under a name; the saved list.
    page.get_by_role("button", name="as an automation").first.click()
    page.locator("#save-name").fill(SAVE_NAME)
    page.locator("#save-description").fill("Two-fold dye series in A1-A8, read at 450/600 nm")
    page.locator("dialog.save-dialog").get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#automation-list")).to_contain_text(SAVE_NAME)
    expect(page.locator("#automation-list")).to_contain_text("11 steps")

    # 5. New chat; Modify with the attached steps; the change and its dry run.
    page.get_by_role("button", name="New chat").click()
    page.get_by_role("button", name=f"Modify: {SAVE_NAME}").click()
    # Modify first loads the saved steps from the console, then attaches them and fills the message box:
    # typing before that would send the message without the steps.
    expect(page.get_by_label("Message to the model")).to_have_value(
        f'Change the saved automation "{SAVE_NAME}": ', timeout=15_000
    )
    send(page, MODIFY_MESSAGE, append=True)
    expect(chat).to_contain_text("Saved automation received (11 steps)", timeout=60_000)
    expect(chat).to_contain_text("Shall I run it?", timeout=60_000)

    # 6. The second approval and report, over twelve wells.
    send(page, YES)
    approve(page, SECOND_NAME)
    expect(chat).to_contain_text("6. Report.", timeout=90_000)
    expect(chat).to_contain_text("A12")
    expect(chat).to_contain_text("replace the old one).")


def test_the_whole_demonstration(open_page: Any) -> None:
    run = open_page("demo")
    run.sign_in()
    page = run.page
    expect(page.locator("#page-claude-status")).to_have_text("Claude: on your Claude account")
    expect(page.locator("#page-tier")).to_be_visible()

    play_the_demonstration(page)

    # What went to Claude: labmux's system prompt and the bench's instructions in a leading user turn,
    # the eleven tools, no cache, memoryless calls that start and end on a user turn.
    calls = page.evaluate("window.__claudeStub.calls")
    assert len(calls) >= 12
    for call in calls:
        turns = call["input"]
        assert turns[0]["role"] == "user" and turns[-1]["role"] == "user"
        assert call["options"]["cache"] is False and call["options"]["modelTier"] == "default"
        assert call["options"]["onText"] == "function" and call["options"]["signal"] is True
    first = calls[0]["input"][0]["content"]
    for tool in (
        "list_devices",
        "describe_device",
        "read_properties",
        "execute_command",
        "run_protocol",
        "get_job",
        "cancel_job",
        "get_lab_status",
        "wait",
        "stop_device",
        "emergency_stop",
    ):
        assert f"- {tool}:" in first
    assert "Offer to save" in first
    # Two conversations (the second after New chat and Modify); each call of one starts with what the call
    # before it sent but for the closing reminder, which moves to the new end.
    reminder = '\n\n(Reply with one JSON object: {"say": "...", "calls": [...]}.)'
    sent = [[turn["content"] for turn in call["input"]] for call in calls]
    assert [len(texts) for texts in sent].count(1) == 2
    for before, after in itertools.pairwise(sent):
        assert after[-1].endswith(reminder)
        if len(after) == 1:
            continue  # a new conversation
        assert after[: len(before) - 1] == before[:-1]
        assert after[len(before) - 1].startswith(before[-1][: -len(reminder)])
    # The chat names the model as the replies give it: through the page, with the tier asked for.
    expect(page.locator("#chat")).to_contain_text("claude-via-page, default tier")
    assert run.errors == []

    # The audit log: the model asked, the person approved, twice.
    audit = page.evaluate("fetch('/api/audit?limit=500').then(r => r.json())")
    approved = [r for r in audit["records"] if r["event"] == "approval.granted"]
    assert len(approved) == 2 and all(r.get("approver") == OPERATOR for r in approved)
    saved = page.evaluate("fetch('/api/automations').then(r => r.json())")
    assert [a["name"] for a in saved["automations"]] == [SAVE_NAME]
    json.dumps(audit)  # it is plain data


def test_the_tier_setting_reaches_claude(open_page: Any) -> None:
    run = open_page("demo")
    run.sign_in()
    page = run.page
    page.locator("#page-tier").select_option("quick")
    send(page, "What is on the bench?")
    expect(page.locator("#chat-body")).to_contain_text("I am the test stand-in", timeout=30_000)
    calls = page.evaluate("window.__claudeStub.calls")
    assert calls[-1]["options"]["modelTier"] == "quick"
