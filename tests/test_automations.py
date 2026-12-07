"""Saved automations: the store, the console's API and the terminal chat's /save, /load, /automations.

A saved automation is a protocol's steps under a name; nothing runs from it by
itself.  These tests check that the store is safe by construction (names,
paths, links, bounds, files it cannot understand), that what a protocol job
ran is what is saved, that a saved automation goes back through
``run_protocol`` unchanged, and that the front ends hand the steps to the
model rather than running them.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

import labmux.chat as chat_module
from labmux import CallContext, Lab, SafetyPolicy, Toolset
from labmux.agent import call
from labmux.automations import (
    MAX_FILE_BYTES,
    AutomationExistsError,
    AutomationNotFoundError,
    AutomationStore,
    handback_text,
    step_lines,
)
from labmux.chat import run_chat
from labmux.errors import ConfigurationError, InvalidParametersError, ProtocolValidationError
from labmux.jobs import Job
from labmux.protocol import MAX_STEPS, check_step_shapes
from test_chat import Backends, CtrlC, Keyboard, Terminal, finish, sim_lab
from test_web_api import BEARER, PAGE, build, client_for, error_of, events_of, sign_in

pytestmark = pytest.mark.anyio

CTX = CallContext(actor="model:test", source="test", session_id="s-1")

#: Every kind of step, on the devices of ``sim_lab`` (scale_1: tare, mass_g).
STEPS: list[dict[str, Any]] = [
    {"device": "scale_1", "command": "tare", "label": "zero the balance"},
    {"wait_s": 0.01},
    {"wait_until": {"device": "scale_1", "property": "mass_g", "op": ">=", "value": 0, "timeout_s": 5}},
    {"read": {"device": "scale_1", "properties": ["mass_g"]}},
]


def quiet_lab() -> Lab:
    """The chat tests' simulated bench, with nothing that needs a person's approval."""
    return sim_lab(SafetyPolicy(confirm_at=None))


async def finished_protocol(lab: Lab, steps: list[dict[str, Any]] | None = None) -> Job:
    job = await lab.run_protocol(steps or STEPS, name="tare and read", ctx=CTX)
    assert isinstance(job, Job)
    assert await job.wait(5)
    return job


# -- the store -------------------------------------------------------------------------------------


def test_save_load_list_delete_round_trip(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path / "automations")
    assert store.list() == []  # no directory yet: nothing saved, nothing created
    assert not (tmp_path / "automations").exists()
    saved = store.save(
        "tare-and-read", STEPS, description="zero, wait, read", saved_by="kim", source_job="job-1"
    )
    path = tmp_path / "automations" / "tare-and-read.yaml"
    assert path.is_file()
    on_disk = yaml.safe_load(path.read_text())
    assert list(on_disk) == ["name", "description", "saved_at", "saved_by", "source_job", "steps"]
    assert on_disk["saved_at"].endswith("Z") and on_disk["saved_by"] == "kim"
    loaded = store.load("tare-and-read")
    assert loaded == saved
    assert loaded["steps"] == check_step_shapes(STEPS)
    assert store.list() == [
        {
            "name": "tare-and-read",
            "description": "zero, wait, read",
            "saved_at": saved["saved_at"],
            "saved_by": "kim",
            "step_count": 4,
            "devices": ["scale_1"],
        }
    ]
    store.delete("tare-and-read")
    assert store.list() == [] and not path.exists()
    with pytest.raises(AutomationNotFoundError) as missing:
        store.load("tare-and-read")
    assert missing.value.hint
    with pytest.raises(AutomationNotFoundError):
        store.delete("tare-and-read")
    assert not list((tmp_path / "automations").glob(".*.tmp"))  # nothing left of the atomic write


@pytest.mark.parametrize(
    "name",
    ["", "A", "Upper", "-lead", "_lead", "a.b", "a/b", "../x", "..", ".", "a b", "x" * 64, "é", "a\x00"],
)
def test_names_that_are_not_names_are_refused(tmp_path: Path, name: str) -> None:
    store = AutomationStore(tmp_path)
    for attempt in (
        lambda: store.save(name, STEPS),
        lambda: store.load(name),
        lambda: store.delete(name),
    ):
        with pytest.raises(InvalidParametersError) as refused:
            attempt()
        assert "lower-case" in (refused.value.hint or "")
    assert list(tmp_path.iterdir()) == []


def test_good_names_are_taken(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path)
    for name in ("a", "0", "plate_wash-2", "x" * 63):
        store.save(name, STEPS)
    assert [item["name"] for item in store.list()] == sorted(["a", "0", "plate_wash-2", "x" * 63])


def test_a_taken_name_needs_replace(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path)
    store.save("wash", STEPS, description="first")
    with pytest.raises(AutomationExistsError) as taken:
        store.save("wash", STEPS[:1], description="second")
    assert "replace" in (taken.value.hint or "")
    assert store.load("wash")["description"] == "first"
    store.save("wash", STEPS[:1], description="second", replace=True)
    assert store.load("wash")["description"] == "second" and len(store.load("wash")["steps"]) == 1


def test_steps_must_have_the_shape_run_protocol_takes(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path)
    for bad in ([], "not a list", [{"device": "x"}], [{"wait_s": -1}], [{"wait_s": 1, "extra": 2}], [42]):
        with pytest.raises(ProtocolValidationError) as refused:
            store.save("bad", bad)
        assert refused.value.hint
    with pytest.raises(ProtocolValidationError, match="at most"):
        store.save("long", [{"wait_s": 1}] * (MAX_STEPS + 1))
    store.save("longest", [{"wait_s": 1}] * MAX_STEPS)
    assert not (tmp_path / "bad.yaml").exists()


def test_device_id_is_saved_as_device(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path)
    saved = store.save("alias", [{"device_id": "scale_1", "command": "tare"}])
    assert saved["steps"] == [{"device": "scale_1", "command": "tare"}]


def test_a_file_too_large_is_neither_written_nor_read(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path)
    huge = [{"device": "d", "command": "c", "params": {"text": "x" * 1000}}] * 300
    with pytest.raises(ConfigurationError, match="bytes"):
        store.save("huge", huge)
    (tmp_path / "big.yaml").write_text("steps:\n" + "- {wait_s: 1}\n" * (MAX_FILE_BYTES // 10))
    with pytest.raises(ConfigurationError, match="larger than") as refused:
        store.load("big")
    assert "big.yaml" in (refused.value.hint or "")


@pytest.mark.parametrize(
    ("content", "why"),
    [
        ("steps: [unclosed", "not valid YAML"),
        ("- just a list", "mapping"),
        ("name: x\n", "no list of steps"),
        ("steps:\n- {nonsense: 1}\n", "not valid steps"),
        ("steps: !!python/object/apply:os.system ['true']\n", "not valid YAML"),
        (b"\xff\xfe steps", "not valid YAML"),
    ],
)
def test_a_file_that_cannot_be_understood_is_named_with_a_hint(
    tmp_path: Path, content: Any, why: str
) -> None:
    store = AutomationStore(tmp_path)
    target = tmp_path / "broken.yaml"
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content)
    with pytest.raises(ConfigurationError) as refused:
        store.load("broken")
    assert "'broken'" in refused.value.message and why in refused.value.message
    assert "broken.yaml" in (refused.value.hint or "")
    (listed,) = store.list()
    assert listed["name"] == "broken" and why in listed["error"]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_links_are_never_followed_out_of_the_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text(yaml.safe_dump({"steps": STEPS}))
    store = AutomationStore(tmp_path / "automations")
    store.directory.mkdir()
    (store.directory / "sneaky.yaml").symlink_to(outside)
    with pytest.raises(ConfigurationError, match="symbolic link"):
        store.load("sneaky")
    with pytest.raises(ConfigurationError, match="symbolic link"):
        store.save("sneaky", STEPS, replace=True)
    assert store.list() == []
    store.delete("sneaky")  # removes the link, not what it points to
    assert outside.is_file() and not (store.directory / "sneaky.yaml").is_symlink()


def test_handback_text_and_step_lines() -> None:
    automation = {"name": "tare-and-read", "steps": check_step_shapes(STEPS)}
    text = handback_text(automation)
    head, rest = text.split("\n", 1)
    assert head == 'Saved automation "tare-and-read" (steps for run_protocol, JSON):'
    assert rest.startswith("```json\n") and rest.endswith("\n```")
    assert json.loads(rest[len("```json\n") : -len("\n```")]) == automation["steps"]
    lines = step_lines(automation["steps"])
    assert lines[0] == '  1. scale_1: tare()  "zero the balance"'
    assert lines[1] == "  2. wait 0.01 s"
    assert lines[2] == "  3. wait until scale_1.mass_g >= 0 (give up after 5 s)"
    assert lines[3] == "  4. read scale_1: mass_g"


async def test_a_saved_automation_goes_back_through_run_protocol(tmp_path: Path) -> None:
    lab = quiet_lab()
    async with lab:
        job = await finished_protocol(lab)
        assert job.state.value == "succeeded"
        assert job.protocol_steps == check_step_shapes(STEPS)
        assert "protocol_steps" not in job.snapshot()
        store = AutomationStore(tmp_path)
        store.save("again", job.protocol_steps, source_job=job.id)
        steps = store.load("again")["steps"]
        plan = await lab.run_protocol(steps, name="again", ctx=CTX, dry_run=True)
        assert isinstance(plan, dict) and len(plan["steps"]) == 4
        again = await lab.run_protocol(
            steps, name="again", ctx=CallContext(actor="model:test", source="test")
        )
        assert isinstance(again, Job) and await again.wait(5)
        assert again.state.value == "succeeded" and again.protocol_steps == job.protocol_steps


async def test_a_dry_run_and_a_command_keep_no_steps() -> None:
    lab = quiet_lab()
    async with lab:
        before = {job.id for job in lab.jobs.recent(50)}
        await lab.run_protocol(STEPS, name="dry", ctx=CTX, dry_run=True)
        assert {job.id for job in lab.jobs.recent(50)} == before  # a dry run makes no job
        command = await lab.submit("scale_1", "tare", {}, ctx=CTX)
        assert command.kind == "command" and command.protocol_steps == []


# -- the console's API -----------------------------------------------------------------------------


async def test_the_api_saves_lists_gets_and_deletes(tmp_path: Path) -> None:
    lab = quiet_lab()
    async with lab:
        store = AutomationStore(tmp_path / "automations")
        app = build(lab, automations=store)
        try:
            async with client_for(app) as http:
                cookie = await sign_in(http)
                session = (
                    await http.get("/api/session", headers={**cookie, "sec-fetch-site": "same-origin"})
                ).json()
                assert session["automations"] is True
                job = await finished_protocol(lab)
                saved = await http.post(
                    "/api/automations",
                    json={"name": "tare-and-read", "job_id": job.id, "description": "zero and read"},
                    headers={**cookie, **PAGE},
                )
                assert saved.status_code == 201, saved.text
                assert saved.json() == {"name": "tare-and-read", "step_count": 4, "source_job": job.id}
                assert (tmp_path / "automations" / "tare-and-read.yaml").is_file()
                (record,) = events_of(lab, "automation.saved")
                assert record["operator"] == "pat" and record["job"] == job.id

                listed = (await http.get("/api/automations", headers=BEARER)).json()
                assert [item["name"] for item in listed["automations"]] == ["tare-and-read"]
                assert listed["automations"][0]["step_count"] == 4
                assert listed["automations"][0]["saved_by"] == "pat"

                one = await http.get("/api/automations/tare-and-read", headers=BEARER)
                assert one.status_code == 200
                body = one.json()
                assert body["steps"] == job.protocol_steps and body["source_job"] == job.id
                assert body["description"] == "zero and read"
                assert body["handback"] == handback_text(store.load("tare-and-read"))

                taken = await http.post(
                    "/api/automations", json={"name": "tare-and-read", "job_id": job.id}, headers=BEARER
                )
                assert taken.status_code == 409 and error_of(taken)["type"] == "automation_exists"
                replaced = await http.post(
                    "/api/automations",
                    json={"name": "tare-and-read", "job_id": job.id, "replace": True},
                    headers=BEARER,
                )
                assert replaced.status_code == 201
                # Without a description the protocol's own name is kept.
                assert store.load("tare-and-read")["description"] == "tare and read"

                gone = await http.request(
                    "DELETE", "/api/automations/tare-and-read", json={}, headers={**cookie, **PAGE}
                )
                assert gone.status_code == 200 and gone.json() == {"deleted": True, "name": "tare-and-read"}
                assert (await http.get("/api/automations", headers=BEARER)).json() == {"automations": []}
                assert events_of(lab, "automation.deleted")
        finally:
            await app.state.console.aclose()


async def test_the_api_refuses_what_cannot_be_saved(tmp_path: Path) -> None:
    lab = quiet_lab()
    async with lab:
        app = build(lab, automations=AutomationStore(tmp_path))
        try:
            async with client_for(app) as http:
                job = await finished_protocol(lab)
                command = await lab.submit("scale_1", "tare", {}, ctx=CTX)
                await command.wait(5)

                async def post(body: dict[str, Any]) -> Any:
                    return await http.post("/api/automations", json=body, headers=BEARER)

                cases: list[tuple[dict[str, Any], int, str]] = [
                    ({"name": "Bad Name", "job_id": job.id}, 400, "invalid_parameters"),
                    ({"name": "../x", "job_id": job.id}, 400, "invalid_parameters"),
                    ({"job_id": job.id}, 400, "invalid_parameters"),
                    ({"name": "ok"}, 400, "invalid_parameters"),
                    ({"name": "ok", "job_id": command.id}, 400, "invalid_parameters"),
                    ({"name": "ok", "job_id": "job-00000000"}, 404, "unknown_job"),
                    ({"name": "ok", "job_id": job.id, "replace": "yes"}, 400, "invalid_parameters"),
                    ({"name": "ok", "job_id": job.id, "description": 5}, 400, "invalid_parameters"),
                    ({"name": "ok", "job_id": job.id, "steps": []}, 400, "unknown_field"),
                ]
                for body, status, kind in cases:
                    response = await post(body)
                    assert response.status_code == status, (body, response.text)
                    assert error_of(response)["type"] == kind, body
                not_a_protocol = error_of(await post({"name": "ok", "job_id": command.id}))
                assert "not a protocol" in not_a_protocol["message"]
                missing = await http.get("/api/automations/nothing-here", headers=BEARER)
                assert missing.status_code == 404 and error_of(missing)["type"] == "unknown_automation"
                bad = await http.get("/api/automations/Bad%20Name", headers=BEARER)
                assert bad.status_code == 400
                absent = await http.request(
                    "DELETE", "/api/automations/nothing-here", json={}, headers=BEARER
                )
                assert absent.status_code == 404
                (tmp_path / "broken.yaml").write_text("steps: [")
                broken = await http.get("/api/automations/broken", headers=BEARER)
                assert broken.status_code == 500 and error_of(broken)["type"] == "configuration_error"
                assert list(tmp_path.iterdir()) == [tmp_path / "broken.yaml"]
        finally:
            await app.state.console.aclose()


async def test_the_api_needs_the_operator(tmp_path: Path) -> None:
    lab = quiet_lab()
    async with lab:
        app = build(lab, automations=AutomationStore(tmp_path))
        try:
            async with client_for(app) as http:
                job = await finished_protocol(lab)
                for method, path, body in [
                    ("GET", "/api/automations", None),
                    ("GET", "/api/automations/x", None),
                    ("POST", "/api/automations", {"name": "x", "job_id": job.id}),
                    ("DELETE", "/api/automations/x", {}),
                ]:
                    response = await http.request(method, path, json=body, headers=PAGE)
                    assert response.status_code == 401, (method, path)
                    wrong = await http.request(
                        method, path, json=body, headers={"authorization": "Bearer nope"}
                    )
                    assert wrong.status_code == 401
                assert list(tmp_path.iterdir()) == []
        finally:
            await app.state.console.aclose()


async def test_without_a_store_the_routes_say_why(tmp_path: Path) -> None:
    lab = quiet_lab()
    async with lab:
        app = build(lab)
        try:
            async with client_for(app) as http:
                assert (await http.get("/api/session", headers=BEARER)).json()["automations"] is False
                for method, path in [
                    ("GET", "/api/automations"),
                    ("GET", "/api/automations/x"),
                    ("POST", "/api/automations"),
                    ("DELETE", "/api/automations/x"),
                ]:
                    body: dict[str, Any] | None = {} if method != "GET" else None
                    response = await http.request(method, path, json=body, headers=BEARER)
                    assert response.status_code == 404
                    error = error_of(response)
                    assert error["type"] == "automations_unavailable" and "lab.yaml" in error["hint"]
        finally:
            await app.state.console.aclose()


# -- the terminal chat -----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def instant_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "APPROVAL_MIN_READ_S", 0.0)


async def _start_chat(
    lab: Lab, backends: Backends, store: AutomationStore | None
) -> tuple[Keyboard, Terminal, asyncio.Task[int]]:
    keyboard, term = Keyboard(), Terminal()
    task = asyncio.ensure_future(
        run_chat(
            lab,
            Toolset(lab),
            backends,
            operator="kim",
            lines=keyboard,
            out=term,
            err=Terminal(),
            interactive=True,
            color=False,
            sigint=CtrlC(),
            automations=store,
        )
    )
    await term.wait_for("/help")
    return keyboard, term, task


async def test_the_chat_saves_the_last_protocol_and_hands_it_back(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path / "automations")
    run = call("run_protocol", steps=STEPS, name="tare and read")
    backends = Backends([run, "Done: the balance reads 0 g.", "Submitting the saved steps again."])
    lab = quiet_lab()
    async with lab:
        keyboard, term, task = await _start_chat(lab, backends, store)
        keyboard.type("/save early")
        await term.wait_for("has not run a protocol yet")
        keyboard.type("zero the balance and read it")
        await term.wait_for("Done: the balance reads 0 g.")
        await term.idle()
        keyboard.type("/save tare-and-read")
        await term.wait_for("/load tare-and-read brings them back")
        assert "Saved the 4 steps of job-" in term.text
        assert str(tmp_path / "automations" / "tare-and-read.yaml") in term.text
        (job,) = [j for j in lab.jobs.recent(10) if j.kind == "protocol"]
        assert store.load("tare-and-read")["source_job"] == job.id
        assert store.load("tare-and-read")["saved_by"] == "kim"
        keyboard.type("/save tare-and-read")
        await term.wait_for("exists already")

        keyboard.type("/automations")
        await term.wait_for("tare-and-read  4 steps on scale_1")
        keyboard.type("/load tare-and-read")
        await term.wait_for("go to the model with your next message")
        assert '  1. scale_1: tare()  "zero the balance"' in term.text
        assert len(backends.last.user_texts) == 1  # loading sends nothing
        keyboard.type("run it again")
        await term.wait_for("Submitting the saved steps again.")
        sent = backends.last.user_texts[-1]
        assert sent.startswith("run it again\n\n")
        assert sent.endswith(handback_text(store.load("tare-and-read")))
        assert len([j for j in lab.jobs.recent(10) if j.kind == "protocol"]) == 1  # nothing ran by itself
        keyboard.type("/quit")
        assert await finish(task) == 0


async def test_the_chat_commands_explain_themselves(tmp_path: Path) -> None:
    lab = quiet_lab()
    async with lab:
        keyboard, term, task = await _start_chat(lab, Backends(["ok"]), AutomationStore(tmp_path))
        keyboard.type("/help")
        await term.wait_for("/automations            the saved automations")
        keyboard.type("/automations")
        await term.wait_for("No saved automations yet.")
        keyboard.type("/load")
        await term.wait_for("usage: /load NAME")
        keyboard.type("/load nothing")
        await term.wait_for("no saved automation named 'nothing'")
        keyboard.type("/save")
        await term.wait_for("usage: /save NAME")
        command = await lab.submit("scale_1", "tare", {}, ctx=CTX)
        await command.wait(5)
        keyboard.type(f"/save x {command.id}")
        await term.wait_for("is not a protocol")
        keyboard.type("/save Bad")
        await term.wait_for("is not a valid automation name")
        keyboard.type("/quit")
        assert await finish(task) == 0

    lab = quiet_lab()
    async with lab:
        keyboard, term, task = await _start_chat(lab, Backends(["ok"]), None)
        keyboard.type("/automations")
        await term.wait_for("Saved automations are not available here")
        keyboard.type("/quit")
        assert await finish(task) == 0


# -- the command line ------------------------------------------------------------------------------


@pytest.fixture
def initialised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``labmux init`` in an empty working directory; returns the directory."""
    from labmux import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LABMUX_CONFIG", raising=False)
    assert cli.main(["init"]) == 0
    return tmp_path


async def test_serve_keeps_automations_next_to_the_configuration(initialised: Path) -> None:
    from labmux import cli
    from test_cli import http, serving

    tmp_path = initialised
    async with serving("serve", "--port", "0", "--no-chat") as (info, _out, _err):
        status, session = await http("GET", f"{info['url']}/api/session", token=info["token"])
        assert status == 200 and session["automations"] is True
        status, body = await http("GET", f"{info['url']}/api/automations", token=info["token"])
        assert status == 200 and body == {"automations": []}
    assert cli._automation_store(tmp_path / "lab.yaml").directory == tmp_path / "automations"
