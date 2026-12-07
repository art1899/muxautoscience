"""Stage 1: the lab and labmux's real console page in the browser, without Claude.

The page starts the demo bench in Pyodide, the console's own sign-in takes a
name only, the eleven simulated instruments are listed live, the emergency
stop engages and resets through the console's own controls, and the console's
API answers through the page's bridge - with its gate in place.
"""

from __future__ import annotations

from typing import Any

from playwright.sync_api import expect

DEVICES = [
    "liquid_handler",
    "plate_reader",
    "heater_shaker",
    "centrifuge",
    "balance",
    "thermocycler",
    "plate_sealer",
    "hotplate",
]


def test_sign_in_with_a_name_only_and_see_the_devices_live(open_page: Any) -> None:
    run = open_page()
    page = run.page
    expect(page.locator("#signin-token-field")).to_be_hidden()
    expect(page.locator("#signin-code-note")).to_contain_text("This page made its own sign-in code")
    run.sign_in()
    expect(page.locator("#mode-banner")).to_contain_text("SIMULATED")
    expect(page.locator("#operator-name")).to_have_text("Dr. Rivera")
    rows = page.locator("#device-list .device")
    expect(rows).to_have_count(11)
    for device in DEVICES:
        expect(page.locator("#device-list")).to_contain_text(device)
    # The token never shows: not in the address, not in the page.
    assert "token" not in page.url
    token = page.evaluate("window.labmuxPage.signInToken()")
    assert token not in page.content()
    assert run.errors == []


def test_the_chat_says_why_it_is_not_available_and_what_to_do(open_page: Any) -> None:
    run = open_page()
    run.sign_in()
    chat = run.page.locator("#chat")
    expect(chat).to_contain_text("The chat is not available here.")
    expect(chat).to_contain_text("Claude is not available in this view of the page")
    steps = chat.locator(".chat-unavailable li")
    expect(steps).to_have_text(
        [
            "Create or log in to your Claude account",
            "Reopen the given link and click the duplicate button on the top left drop down menu",
            "Enjoy :)",
        ]
    )
    expect(chat).not_to_contain_text("MCP client")
    expect(run.page.locator("#page-claude-status")).to_have_text("Claude: not available in this view.")


def test_emergency_stop_engages_and_a_person_resets_it(open_page: Any) -> None:
    run = open_page()
    run.sign_in()
    page = run.page
    page.locator("#estop").click()
    panel = page.locator("#estop-panel")
    expect(panel).to_be_visible(timeout=15_000)
    expect(panel).to_contain_text("ENGAGED", ignore_case=True)
    status = page.evaluate("fetch('/api/status').then(r => r.json())")
    assert status["emergency_stop"]["engaged"] is True
    assert status["emergency_stop"]["engaged_by"] == "Dr. Rivera"
    # The reset is deliberate: a note and an acknowledgement, in the console's own form.
    panel.get_by_role("button", name="Reset\u2026").click()
    page.locator("#reset-note").fill("Checked the bench: nothing was running. Safe to continue.")
    page.locator("#reset-ack").check()
    page.get_by_role("button", name="Reset the emergency stop").click()
    expect(page.locator("#estop-panel")).not_to_contain_text("ENGAGED", timeout=15_000)
    status = page.evaluate("fetch('/api/status').then(r => r.json())")
    assert status["emergency_stop"]["engaged"] is False
    audit = page.evaluate("fetch('/api/audit?limit=50').then(r => r.json())")
    events = [record["event"] for record in audit["records"]]
    assert "estop.engaged" in events and "estop.reset" in events
    assert run.errors == []


def test_the_api_answers_through_the_page_and_its_gate_holds(open_page: Any) -> None:
    run = open_page()
    run.sign_in()
    page = run.page
    result = page.evaluate(
        """async () => {
          const out = {};
          const lab = await (await fetch('/api/lab')).json();
          out.devices = lab.devices.length;
          out.simulated = lab.devices.every((d) => d.simulated);
          const read = await fetch('/api/devices/plate_reader/read', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: '{}'});
          out.read = read.status;
          out.properties = Object.keys((await read.json()).properties).length;
          const wrongType = await fetch('/api/jobs/x/cancel', {method: 'POST', body: '{}'});
          out.wrongType = wrongType.status;
          const missing = await fetch('/api/no-such-thing');
          out.missing = [missing.status, (await missing.json()).error.type];
          const command = await fetch('/api/devices/heater_shaker/stop', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify({reason: 'test'})});
          out.stop = [command.status, (await command.json()).outcome];
          const jobs = await (await fetch('/api/jobs?limit=5')).json();
          out.jobs = Array.isArray(jobs.jobs);
          const other = await fetch('https://example.invalid/api/lab').then(() => 'reached', () => 'blocked');
          out.other = other;
          return out;
        }"""
    )
    assert result["devices"] == 11 and result["simulated"]
    assert result["read"] == 200 and result["properties"] > 0
    assert result["wrongType"] == 415  # the gate: a change must be JSON
    assert result["missing"] == [404, "unknown_endpoint"]
    assert result["stop"] == [200, "stopped"]
    assert result["jobs"] is True
    assert result["other"] == "blocked"  # only /api/... is answered in the page; the rest is real fetch
    # That refusal was this test's own request, not the page's: the fixture fails a test on any other.
    refused = [line for line in run.blocked if "https://example.invalid/api/lab" in line]
    assert refused
    run.console[:] = [line for line in run.console if line not in refused]


def test_signing_out_and_in_again_needs_no_code(open_page: Any) -> None:
    run = open_page()
    run.sign_in()
    page = run.page
    page.get_by_role("button", name="Sign out").click()
    expect(page.locator("#signin")).to_be_visible()
    expect(page.locator("#signin-token-field")).to_be_hidden()
    run.sign_in("Ana")
    expect(page.locator("#operator-name")).to_have_text("Ana")
    unauthenticated = page.evaluate(
        "window.labmuxPage.ready.then(() => fetch('/api/session', {method: 'DELETE', "
        "headers: {'Content-Type': 'application/json'}, body: '{}'}))"
        ".then(() => fetch('/api/lab')).then(r => r.status)"
    )
    assert unauthenticated == 401


def test_a_device_panel_reads_live_values(open_page: Any) -> None:
    run = open_page()
    run.sign_in()
    page = run.page
    row = page.locator("#device-list .device", has_text="plate_reader")
    row.get_by_role("button", name="Details").click()
    expect(page.locator("#device-list")).to_contain_text("temperature", timeout=15_000)
    assert run.errors == []
