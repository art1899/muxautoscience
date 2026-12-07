"""The operator console's JSON API, its event stream, presence and the server that runs it.

Requests go through the whole application - the gate included - the way the
page (session cookie, ``Origin``) or a program (``Authorization: Bearer``)
sends them.  Most tests use an ASGI transport; the event stream and the
shutdown are tested over a real loopback socket, because an ASGI transport
buffers whole responses.  Time that matters (sessions, the approval delay,
presence) is a :class:`FakeTime` the tests move by hand.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest

from conftest import Approver, make_lab
from labmux import CallContext, Lab, Risk, SafetyPolicy, Toolset, command
from labmux.errors import AuditError, ConfigurationError, RateLimitedError
from labmux.jobs import Job, JobState
from labmux.web import ConsoleServer, create_app, default_allowed_hosts, run_console
from labmux.web.presence import Presence
from toys import ToyCentrifuge, ToyHeaterShaker, ToyScale


class ParkingShaker(ToyHeaterShaker):
    """A heater-shaker with a step that cannot be interrupted and lasts until the test lets it end.

    (Its ``home`` cannot be interrupted either, but it has a hard time limit of 0.2 s: on a slow
    machine the test could not count on catching it under way, nor on it ending in time.)
    """

    driver = "test.parking_shaker"

    def setup(self) -> None:
        super().setup()
        self.parked = asyncio.Event()

    @command(risk=Risk.MODERATE)
    async def park(self) -> None:
        """Park the plate clamp (cannot be interrupted)."""
        self.calls.append(("park", {}))
        await self.parked.wait()


pytestmark = pytest.mark.anyio

HOST = "127.0.0.1:8765"
ORIGIN = f"http://{HOST}"
#: Distinctive enough to be searched for in every body, event, record and log line.
TOKEN = "Zq7opTok-4f9c1e0b2a7d-operator-token-for-tests"
BEARER = {"authorization": f"Bearer {TOKEN}"}
#: What a browser's fetch() from the console's own page carries on a state change ...
PAGE = {"origin": ORIGIN, "sec-fetch-site": "same-origin"}
#: ... and on a GET (browsers send no Origin with same-origin GET requests).
PAGE_GET = {"sec-fetch-site": "same-origin"}
#: A model's request through some other front end (an MCP client, say): no approver of its own.
MODEL = CallContext(actor="model:test", source="mcp", session_id="mcp-session-1")


class FakeTime:
    """Monotonic time and a sleep that move only when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        wake = asyncio.get_running_loop().create_future()
        entry = (self.now + delay, wake)
        self._sleepers.append(entry)
        try:
            await wake
        finally:
            self._sleepers.remove(entry)

    async def advance(self, seconds: float) -> None:
        self.now += seconds
        for deadline, wake in list(self._sleepers):
            if deadline <= self.now and not wake.done():
                wake.set_result(None)
        await settle()


async def settle(rounds: int = 10) -> None:
    """Give every task that can run a few turns."""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def until(condition: Callable[[], bool], timeout_s: float = 10.0) -> None:
    """Wait (in real time, briefly) until ``condition()`` holds."""
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.002)


def new_lab(**policy: Any) -> Lab:
    lab = make_lab(SafetyPolicy(**policy) if policy else None)
    lab.add_device(ToyCentrifuge("cf_1", name="Centrifuge"))
    return lab


@pytest.fixture
async def lab() -> AsyncIterator[Lab]:
    lab = new_lab(stop_timeout_s=0.05)
    async with lab:
        yield lab


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


def build(lab: Lab, fake: FakeTime | None = None, **options: Any) -> Any:
    fake = fake or FakeTime()
    options.setdefault("allowed_hosts", [HOST, "localhost:8765"])
    return create_app(lab, Toolset(lab), operator_token=TOKEN, clock=fake, sleep=fake.sleep, **options)


@pytest.fixture
async def app(lab: Lab, fake: FakeTime) -> AsyncIterator[Any]:
    app = build(lab, fake)
    try:
        yield app
    finally:
        await app.state.console.aclose()


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=ORIGIN, trust_env=False)


@pytest.fixture
async def http(app: Any) -> AsyncIterator[httpx2.AsyncClient]:
    async with client_for(app) as client:
        yield client


async def sign_in(client: httpx2.AsyncClient, name: str = "pat") -> dict[str, str]:
    """Sign in like the page does; returns the cookie header to send with later requests."""
    response = await client.post("/api/session", json={"token": TOKEN, "operator": name}, headers=PAGE)
    assert response.status_code == 200, response.text
    value = response.cookies["labmux_session"]
    client.cookies.clear()  # every request below says explicitly what it carries
    return {"cookie": f"labmux_session={value}"}


def error_of(response: httpx2.Response) -> dict[str, Any]:
    body = response.json()
    assert set(body) == {"error"}, body
    error: dict[str, Any] = body["error"]
    assert error["type"] and error["message"] and error["hint"], error
    assert "Traceback" not in response.text
    return error


def events_of(lab: Lab, name: str) -> list[dict[str, Any]]:
    return [record for record in lab.audit.recent(500) if record["event"] == name]


async def pending_request(
    lab: Lab, device_id: str, command: str, params: dict[str, Any] | None = None
) -> Job:
    """A request of a model that waits for an operator's decision (the console must be attached)."""
    job = await lab.submit(device_id, command, params or {}, ctx=MODEL)
    await until(lambda: job.state is JobState.PENDING_APPROVAL and bool(lab.approvals.pending()))
    return job


# -- session -----------------------------------------------------------------------------------------


async def test_sign_in_sets_a_strict_http_only_cookie_and_names_the_operator(
    lab: Lab, http: httpx2.AsyncClient
) -> None:
    response = await http.post("/api/session", json={"token": TOKEN, "operator": "  pat  "}, headers=PAGE)
    assert response.status_code == 200
    info = response.json()
    assert info["operator"] == "pat" and info["via"] == "cookie"
    assert info["lab"]["name"] == "test lab" and info["lab"]["simulated"] is False
    assert info["chat"]["available"] is False and info["chat"]["reason"]
    assert info["version"] and info["console"]["approve_delay_s"] == 1.5
    set_cookie = response.headers["set-cookie"]
    assert set_cookie.startswith("labmux_session=")
    for attribute in ("HttpOnly", "SameSite=Strict", "Path=/"):
        assert attribute in set_cookie
    assert "Secure" not in set_cookie
    session_id = response.cookies["labmux_session"]
    assert session_id and TOKEN not in session_id and session_id not in response.text
    assert [record["operator"] for record in events_of(lab, "console.signin")] == ["pat"]

    http.cookies.clear()
    cookie = {"cookie": f"labmux_session={session_id}"}
    me = await http.get("/api/session", headers={**cookie, **PAGE_GET})
    assert me.status_code == 200 and me.json()["operator"] == "pat"

    out = await http.request("DELETE", "/api/session", json={}, headers={**cookie, **PAGE})
    assert out.status_code == 200 and out.json() == {"signed_out": True}
    assert "Max-Age=0" in out.headers["set-cookie"]
    assert (await http.get("/api/session", headers={**cookie, **PAGE_GET})).status_code == 401
    assert [record["operator"] for record in events_of(lab, "console.signout")] == ["pat"]


async def test_a_secure_console_sets_a_secure_cookie(lab: Lab) -> None:
    app = build(lab, secure_cookies=True)
    try:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=f"https://{HOST}", trust_env=False
        ) as client:
            response = await client.post(
                "/api/session",
                json={"token": TOKEN, "operator": "pat"},
                headers={"origin": f"https://{HOST}"},
            )
            assert response.status_code == 200
            assert response.headers["set-cookie"].endswith("; Secure")
    finally:
        await app.state.console.aclose()


async def test_failed_sign_ins_are_recorded_without_what_was_tried_and_then_limited(
    lab: Lab, http: httpx2.AsyncClient, fake: FakeTime
) -> None:
    near_miss = TOKEN[:-1] + "x"
    response = await http.post("/api/session", json={"token": near_miss, "operator": "pat"}, headers=PAGE)
    assert response.status_code == 401 and error_of(response)["type"] == "unauthenticated"
    assert "set-cookie" not in response.headers
    failed = events_of(lab, "console.signin_failed")
    assert len(failed) == 1 and failed[0]["via"] == "signin"
    assert near_miss not in json.dumps(lab.audit.recent(500))

    for body in (
        {"token": TOKEN},
        {"token": TOKEN, "operator": "<b>pat</b>"},
        {"token": TOKEN, "operator": 7},
    ):
        refused = await http.post("/api/session", json=body, headers=PAGE)
        assert refused.status_code == 400 and error_of(refused)["type"] == "invalid_parameters"
    extra = await http.post(
        "/api/session", json={"token": TOKEN, "operator": "pat", "admin": True}, headers=PAGE
    )
    assert extra.status_code == 400 and error_of(extra)["type"] == "unknown_field"

    for _ in range(4):
        assert (await http.post("/api/session", json={"token": "nope", "operator": "pat"})).status_code == 401
    locked = await http.post("/api/session", json={"token": "nope", "operator": "pat"}, headers=PAGE)
    assert locked.status_code == 429 and error_of(locked)["type"] == "too_many_attempts"
    assert locked.headers["retry-after"] == "60" and "set-cookie" not in locked.headers
    assert len(events_of(lab, "console.signin_failed")) == 5
    # The right token is never locked out: a guesser must not be able to take the console away.
    assert (
        await http.post("/api/session", json={"token": TOKEN, "operator": "pat"}, headers=PAGE)
    ).status_code == 200
    await fake.advance(60)
    assert (await http.post("/api/session", json={"token": "nope", "operator": "pat"})).status_code == 401


async def test_a_program_authenticates_with_the_bearer_token_and_may_name_its_operator(
    http: httpx2.AsyncClient,
) -> None:
    plain = await http.get("/api/session", headers=BEARER)
    assert (
        plain.status_code == 200
        and plain.json()["operator"] == "operator"
        and plain.json()["via"] == "bearer"
    )
    named = await http.get("/api/session", headers={**BEARER, "x-labmux-operator": "sam"})
    assert named.json()["operator"] == "sam"
    # Signing a program out ends nothing: it has no session to end.
    out = await http.request("DELETE", "/api/session", json={}, headers=BEARER)
    assert out.status_code == 200
    assert (await http.get("/api/session", headers=BEARER)).status_code == 200


# -- looking at the lab ---------------------------------------------------------------------------------


async def test_the_lab_its_status_and_its_devices(lab: Lab, http: httpx2.AsyncClient) -> None:
    cookie = await sign_in(http)
    described = (await http.get("/api/lab", headers={**cookie, **PAGE_GET})).json()
    assert described["lab"] == "test lab"
    assert [device["id"] for device in described["devices"]] == ["hs_1", "scale_1", "cf_1"]
    status = (await http.get("/api/status", headers=BEARER)).json()
    assert status["emergency_stop"]["engaged"] is False
    assert set(status["devices"]) == {"hs_1", "scale_1", "cf_1"}
    assert status["pending_approvals"] == []

    device = (await http.get("/api/devices/hs_1", headers=BEARER)).json()
    assert device["state"] == "idle" and device["identity"] == {"serial": "TOY-0001"}
    assert "start_mixing" in device["commands"]

    missing = await http.get("/api/devices/nope", headers=BEARER)
    assert missing.status_code == 404 and error_of(missing)["type"] == "unknown_device"


async def test_reading_a_device(lab: Lab, http: httpx2.AsyncClient) -> None:
    every = await http.post("/api/devices/hs_1/read", json={}, headers=BEARER)
    assert every.status_code == 200
    body = every.json()
    assert body["device_id"] == "hs_1" and body["state"] == "idle"
    assert body["properties"]["speed_rpm"]["value"] == 0.0
    assert body["properties"]["speed_rpm"]["unit"] == "rpm"
    some = (await http.post("/api/devices/hs_1/read", json={"names": ["firmware"]}, headers=BEARER)).json()
    assert set(some["properties"]) == {"firmware"}
    empty = await http.post("/api/devices/hs_1/read", headers={**BEARER, "content-type": "application/json"})
    assert empty.status_code == 200  # no body at all is an empty object

    for names in ("speed_rpm", [1], {"a": 1}):
        refused = await http.post("/api/devices/hs_1/read", json={"names": names}, headers=BEARER)
        assert refused.status_code == 400 and error_of(refused)["type"] == "invalid_parameters"
    unknown = await http.post("/api/devices/hs_1/read", json={"names": ["colour"]}, headers=BEARER)
    assert unknown.status_code == 404 and error_of(unknown)["type"] == "unknown_property"
    nope = await http.post("/api/devices/nope/read", json={}, headers=BEARER)
    assert nope.status_code == 404 and error_of(nope)["type"] == "unknown_device"


# -- jobs and the audit log ---------------------------------------------------------------------------------


async def test_jobs_are_listed_active_first_and_the_operator_may_cancel_anyones(
    lab: Lab, app: Any, http: httpx2.AsyncClient
) -> None:
    done = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 37}, ctx=MODEL)
    assert done.state is JobState.SUCCEEDED
    app.state.console.presence.enter()  # as if a page had the event stream open
    waiting = await pending_request(lab, "hs_1", "start_mixing", {"speed_rpm": 300})

    listed = (await http.get("/api/jobs", headers=BEARER)).json()["jobs"]
    assert [job["job_id"] for job in listed] == [waiting.id, done.id]
    assert listed[0]["status"] == "pending_approval" and listed[0]["actor"] == "model:test"
    assert listed[1]["source"] == "mcp" and listed[1]["finished_at"] is not None
    assert len((await http.get("/api/jobs?limit=1", headers=BEARER)).json()["jobs"]) == 1
    for bad in ("0", "501", "x", "-1", "1.5"):
        refused = await http.get(f"/api/jobs?limit={bad}", headers=BEARER)
        assert refused.status_code == 400 and error_of(refused)["type"] == "invalid_parameters"

    one = await http.get(f"/api/jobs/{done.id}", headers=BEARER)
    assert one.status_code == 200 and one.json()["result"] is None and one.json()["status"] == "succeeded"
    unknown = await http.get("/api/jobs/job-00000000", headers=BEARER)
    assert unknown.status_code == 404 and error_of(unknown)["type"] == "unknown_job"

    # Somebody else's session may not cancel the model's job; the signed-in operator may.
    with pytest.raises(Exception, match="belongs to another session"):
        await lab.cancel(waiting.id, ctx=CallContext(actor="someone", source="mcp", session_id="other"))
    cancelled = await http.post(
        f"/api/jobs/{waiting.id}/cancel", json={}, headers={**BEARER, "x-labmux-operator": "kim"}
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled" and "next" not in cancelled.json()
    assert waiting.state is JobState.CANCELLED and "kim" in waiting.error["message"]
    again = await http.post(f"/api/jobs/{waiting.id}/cancel", json={}, headers=BEARER)
    assert again.status_code == 200 and again.json()["status"] == "cancelled"
    assert (await http.post("/api/jobs/job-00000000/cancel", json={}, headers=BEARER)).status_code == 404
    extra = await http.post(f"/api/jobs/{done.id}/cancel", json={"force": True}, headers=BEARER)
    assert extra.status_code == 400 and error_of(extra)["type"] == "unknown_field"


async def test_a_command_that_cannot_be_interrupted_is_not_cancelled() -> None:
    lab = Lab("test lab", policy=SafetyPolicy(stop_timeout_s=0.05))
    hs = ParkingShaker("hs_1")
    lab.add_device(hs)
    async with lab:
        app = build(lab)
        try:
            async with client_for(app) as http:
                job = await lab.submit(
                    "hs_1",
                    "park",
                    {},
                    ctx=CallContext(
                        actor="pat", source="test", approver_trust="operator", approver=Approver(True)
                    ),
                )
                await until(lambda: job.state is JobState.RUNNING)
                refused = await http.post(f"/api/jobs/{job.id}/cancel", json={}, headers=BEARER)
                assert refused.status_code == 409 and error_of(refused)["type"] == "not_cancellable"
                assert job.state is JobState.RUNNING
                hs.parked.set()
                assert await job.wait(10) and job.state is JobState.SUCCEEDED
        finally:
            await app.state.console.aclose()


async def test_the_audit_tail_is_newest_last(lab: Lab, http: httpx2.AsyncClient) -> None:
    for n in range(5):
        lab.record("test.mark", n=n)
    records = (await http.get("/api/audit?limit=3", headers=BEARER)).json()["records"]
    assert [record["n"] for record in records] == [2, 3, 4]
    assert records[0]["seq"] < records[-1]["seq"]
    assert (await http.get("/api/audit?limit=1000", headers=BEARER)).status_code == 400


# -- stopping -------------------------------------------------------------------------------------------------


async def test_stopping_a_device_acts_at_once_whatever_the_body_says(
    lab: Lab, http: httpx2.AsyncClient
) -> None:
    heater = lab.device("hs_1")
    assert isinstance(heater, ToyHeaterShaker)
    cookie = await sign_in(http, "kim")
    stopped = await http.post("/api/devices/hs_1/stop", json={"reason": "smoke"}, headers={**cookie, **PAGE})
    assert stopped.status_code == 200 and stopped.json()["outcome"] == "stopped"
    assert heater.stops == 1
    # A malformed or odd body never holds a stop back.
    for content in (b"not json", b"[1, 2]", b'{"reason": {"deep": [1]}, "extra": 1}', b""):
        response = await http.post(
            "/api/devices/hs_1/stop",
            content=content,
            headers={**cookie, **PAGE, "content-type": "application/json"},
        )
        assert response.status_code == 200, content
    assert heater.stops == 5
    requested = events_of(lab, "device.stop_requested")
    assert (
        requested[0]["actor"] == "kim"
        and requested[0]["source"] == "console"
        and requested[0]["reason"] == "smoke"
    )
    unknown = await http.post("/api/devices/nope/stop", json={}, headers=BEARER)
    assert unknown.status_code == 404
    assert "emergency_stop" in error_of(unknown)["hint"]


async def test_the_emergency_stop_and_its_deliberate_reset(lab: Lab, http: httpx2.AsyncClient) -> None:
    cookie = await sign_in(http, "kim")
    page = {**cookie, **PAGE}
    engaged = await http.post("/api/estop", json={"reason": "smoke from the hotplate"}, headers=page)
    assert engaged.status_code == 200
    summary = engaged.json()
    assert summary["emergency_stop"]["engaged"] is True
    assert summary["emergency_stop"]["engaged_by"] == "kim"
    assert summary["devices"]["hs_1"]["outcome"] == "stopped"
    assert lab.estop.engaged
    record = events_of(lab, "estop.engaged")[-1]
    assert (record["actor"], record["source"], record["reason"]) == (
        "kim",
        "console",
        "smoke from the hotplate",
    )
    # Engaging it again, with no body at all, is fine.
    assert (
        await http.post("/api/estop", headers={**page, "content-type": "application/json"})
    ).status_code == 200

    for body, kind in (
        ({}, "note_required"),
        ({"acknowledged": True}, "note_required"),
        ({"note": "   ", "acknowledged": True}, "note_required"),
        ({"note": "x" * 501, "acknowledged": True}, "note_required"),
        ({"note": "fixed"}, "acknowledgement_required"),
        ({"note": "fixed", "acknowledged": "true"}, "acknowledgement_required"),
        ({"note": "fixed", "acknowledged": 1}, "acknowledgement_required"),
        ({"note": "fixed", "acknowledged": True, "force": True}, "unknown_field"),
    ):
        refused = await http.post("/api/estop/reset", json=body, headers=page)
        assert refused.status_code == 400 and error_of(refused)["type"] == kind, body
        assert lab.estop.engaged
    reset = await http.post(
        "/api/estop/reset",
        json={"note": "hotplate unplugged, bench checked", "acknowledged": True},
        headers=page,
    )
    assert reset.status_code == 200 and reset.json()["reset"] is True
    assert reset.json()["emergency_stop"]["engaged"] is False
    record = events_of(lab, "estop.reset")[-1]
    assert (record["actor"], record["note"]) == ("kim", "hotplate unplugged, bench checked")
    twice = await http.post("/api/estop/reset", json={"note": "again", "acknowledged": True}, headers=page)
    assert twice.status_code == 200 and twice.json()["reset"] is False


async def test_a_lab_started_under_the_stop_shows_why_and_the_reset_says_what_it_connected() -> None:
    lab = new_lab(stop_timeout_s=0.05)
    await lab.emergency_stop("stopped before the start")
    async with lab:
        app = build(lab)
        try:
            async with client_for(app) as http:
                status = (await http.get("/api/status", headers=BEARER)).json()
                assert status["devices"]["hs_1"]["state"] == "disconnected"
                assert (
                    status["devices"]["hs_1"]["connection"] == "not connected: the emergency stop is engaged"
                )
                assert "pending_approval_count" in status
                # V2/V3: no stop was carried out by this process, and what the reset will connect -
                # with what each driver declares connecting does (the toys declare nothing).
                latch = status["emergency_stop"]
                assert latch["engaged_before_start"] is True
                assert latch["held_back"] == {"cf_1": None, "hs_1": None, "scale_1": None}
                brief = {d["id"]: d for d in (await http.get("/api/lab", headers=BEARER)).json()["devices"]}
                assert brief["cf_1"]["connection"].startswith("not connected")
                reset = await http.post(
                    "/api/estop/reset", json={"note": "checked", "acknowledged": True}, headers=BEARER
                )
                assert reset.status_code == 200 and reset.json()["reset"] is True
                assert reset.json()["devices"] == {"hs_1": None, "scale_1": None, "cf_1": None}
                status = (await http.get("/api/status", headers=BEARER)).json()
                assert (
                    status["devices"]["hs_1"]["state"] == "idle"
                    and "connection" not in status["devices"]["hs_1"]
                )
                assert "held_back" not in status["emergency_stop"]
                again = await http.post(
                    "/api/estop/reset", json={"note": "again", "acknowledged": True}, headers=BEARER
                )
                assert again.json() == {**again.json(), "reset": False, "devices": {}}
        finally:
            await app.state.console.aclose()


async def test_a_stop_is_not_refused_over_the_size_or_type_of_its_body(lab: Lab, app: Any) -> None:
    async with client_for(app) as http:
        big = json.dumps({"reason": "r" * 100_000}).encode()
        stop = await http.post(
            "/api/devices/hs_1/stop", content=big, headers={**BEARER, "content-type": "application/json"}
        )
        assert stop.status_code == 200 and stop.json()["outcome"] == "stopped"
        stop = await http.post("/api/devices/hs_1/stop", content=b"halt", headers=BEARER)  # no content type
        assert stop.status_code == 200 and stop.json()["outcome"] == "stopped"
        engaged = await http.post("/api/estop", content=big, headers={**BEARER, "content-type": "text/plain"})
        assert engaged.status_code == 200 and lab.estop.engaged
        # Everything else still needs a JSON body of bounded size, the reset of the stop included.
        refused = await http.post(
            "/api/estop/reset",
            content=b'{"note": "x", "acknowledged": true}',
            headers={**BEARER, "content-type": "text/plain"},
        )
        assert refused.status_code == 415 and lab.estop.engaged
        refused = await http.post(
            "/api/estop/reset",
            content=json.dumps({"note": "x" * 100_000, "acknowledged": True}).encode(),
            headers={**BEARER, "content-type": "application/json"},
        )
        assert refused.status_code == 413 and lab.estop.engaged


async def test_a_device_that_does_not_confirm_its_stop_is_reported_as_such() -> None:
    lab = new_lab(stop_timeout_s=0.02)
    async with lab:
        scale = lab.device("scale_1")
        assert isinstance(scale, ToyScale)
        scale.unreachable = True
        app = build(lab)
        try:
            async with client_for(app) as http:
                response = await http.post("/api/estop", json={}, headers=BEARER)
                assert response.status_code == 200
                summary = response.json()
                assert summary["devices"]["scale_1"]["outcome"] == "failed"
                assert "NOT ALL DEVICES CONFIRMED A SAFE STATE" in summary["warning"]
                one = await http.post("/api/devices/scale_1/stop", json={}, headers=BEARER)
                assert one.status_code == 200 and one.json()["outcome"] == "failed"
        finally:
            await app.state.console.aclose()


async def test_stops_are_served_while_the_console_shuts_down_and_nothing_else_is(
    lab: Lab, app: Any, http: httpx2.AsyncClient
) -> None:
    app.state.console.begin_shutdown()
    busy = await http.get("/api/status", headers=BEARER)
    assert busy.status_code == 503 and error_of(busy)["type"] == "shutting_down"
    assert (await http.post("/api/devices/hs_1/stop", json={}, headers=BEARER)).status_code == 200
    assert (await http.post("/api/estop", json={}, headers=BEARER)).status_code == 200
    assert lab.estop.engaged


# -- approvals --------------------------------------------------------------------------------------------------


async def test_without_a_console_a_request_that_needs_an_operator_fails_at_once(lab: Lab) -> None:
    job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=MODEL)
    await job.wait(10)
    assert job.state is JobState.DENIED and job.error["code"] == "approval_unavailable"


async def test_approving_and_denying_through_the_console(
    lab: Lab, app: Any, http: httpx2.AsyncClient
) -> None:
    app.state.console.presence.enter()
    assert lab.approvals.channels == ["console"]
    cookie = await sign_in(http, "pat")
    page = {**cookie, **PAGE}
    job = await pending_request(lab, "hs_1", "start_mixing", {"speed_rpm": 300})
    approvals = (await http.get("/api/approvals", headers={**cookie, **PAGE_GET})).json()["approvals"]
    assert len(approvals) == 1
    card = approvals[0]
    assert card["job_id"] == job.id and card["max_risk"] == "moderate" and card["actor"] == "model:test"
    assert 0 < card["seconds_left"] <= 300 and card["required_checks"] == [] and card["approve_in_s"] == 0
    assert card["items"][0]["call"].startswith("hs_1.start_mixing(speed_rpm=300")
    url = f"/api/approvals/{card['approval_id']}"

    # Anything but a JSON boolean is not a decision, and nothing is recorded.
    for body, kind in (
        ({"approved": "true"}, "invalid_decision"),
        ({"approved": 1}, "invalid_decision"),
        ({"approved": None}, "invalid_decision"),
        ({}, "invalid_decision"),
        ({"approved": True, "comment": 5}, "invalid_decision"),
        ({"approved": True, "comment": "x" * 501}, "invalid_decision"),
        ({"approved": True, "confirmed_checks": "all"}, "invalid_decision"),
        ({"approved": True, "digest": 5}, "invalid_decision"),
        ({"approved": True, "all": True}, "unknown_field"),
    ):
        refused = await http.post(url, json=body, headers=page)
        assert refused.status_code == 400 and error_of(refused)["type"] == kind, body
    twice = await http.post(
        url,
        content=b'{"approved": false, "approved": true}',
        headers={**page, "content-type": "application/json"},
    )
    assert twice.status_code == 400 and error_of(twice)["type"] == "malformed_json"
    wrong = await http.post(url, json={"approved": True, "digest": "00000000"}, headers=page)
    assert wrong.status_code == 409 and error_of(wrong)["type"] == "digest_mismatch"
    assert job.state is JobState.PENDING_APPROVAL

    approved = await http.post(
        url, json={"approved": True, "comment": "go", "digest": card["digest"]}, headers=page
    )
    assert approved.status_code == 200
    assert approved.json() == {
        "approval_id": card["approval_id"],
        "outcome": "approved",
        "approver": "pat",
        "channel": "console",
        "job_id": job.id,
    }
    await job.wait(10)
    assert job.state is JobState.SUCCEEDED
    granted = events_of(lab, "approval.granted")[-1]
    assert (granted["approver"], granted["channel"], granted["comment"]) == ("pat", "console", "go")
    # A second answer is refused with the first decision; a different one is put on record.
    late = await http.post(url, json={"approved": False}, headers=page)
    assert late.status_code == 409 and error_of(late)["type"] == "approval_already_decided"
    assert error_of(late)["details"]["first"] == {"approved": True, "approver": "pat", "channel": "console"}
    assert "was already approved by pat (console)" in error_of(late)["message"]
    assert events_of(lab, "approval.late_answer")[-1]["first"]["approver"] == "pat"
    again = await http.post(url, json={"approved": True, "digest": card["digest"]}, headers=page)
    assert again.status_code == 409 and error_of(again)["type"] == "approval_already_decided"
    assert "already approved" in error_of(again)["message"]
    assert len(events_of(lab, "approval.late_answer")) == 1  # the same answer again is no news

    other = await pending_request(lab, "hs_1", "start_mixing", {"speed_rpm": 400})
    pending = lab.approvals.pending()[0]
    denied = await http.post(
        f"/api/approvals/{pending.id}", json={"approved": False, "comment": "not today"}, headers=page
    )
    assert denied.status_code == 200 and denied.json()["outcome"] == "denied"
    await other.wait(10)
    assert other.state is JobState.DENIED and "not today" in other.error["message"]

    unknown = await http.post("/api/approvals/apr-00000000", json={"approved": True}, headers=page)
    assert unknown.status_code == 404
    assert "expired" in error_of(unknown)["hint"]


async def test_to_approve_every_operator_check_must_be_confirmed(
    lab: Lab, app: Any, http: httpx2.AsyncClient
) -> None:
    app.state.console.presence.enter()
    job = await pending_request(lab, "cf_1", "unlock_lid")
    card = (await http.get("/api/approvals", headers=BEARER)).json()["approvals"][0]
    checks = card["required_checks"]
    assert checks == ["The rotor has stopped", "Nobody is reaching into the chamber"]
    url = f"/api/approvals/{card['approval_id']}"
    for confirmed in ([], checks[:1], [check.lower() for check in checks], [*checks, "Something else"]):
        refused = await http.post(url, json={"approved": True, "confirmed_checks": confirmed}, headers=BEARER)
        assert refused.status_code == 409, confirmed
        error = error_of(refused)
        assert error["type"] == "checks_not_confirmed" and error["details"]["required_checks"] == checks
    assert job.state is JobState.PENDING_APPROVAL
    ok = await http.post(
        url, json={"approved": True, "confirmed_checks": list(reversed(checks))}, headers=BEARER
    )
    assert ok.status_code == 200 and ok.json()["outcome"] == "approved"
    await job.wait(10)
    assert job.state is JobState.SUCCEEDED


async def test_a_high_risk_request_cannot_be_approved_on_reflex(
    lab: Lab, app: Any, http: httpx2.AsyncClient, fake: FakeTime
) -> None:
    app.state.console.presence.enter()
    pat = await sign_in(http, "pat")
    sam = await sign_in(http, "sam")
    job = await pending_request(lab, "hs_1", "self_destruct")
    approval_id = lab.approvals.pending()[0].id
    url = f"/api/approvals/{approval_id}"

    unseen = await http.post(url, json={"approved": True}, headers={**pat, **PAGE})
    assert unseen.status_code == 409 and error_of(unseen)["type"] == "not_shown"
    card = (await http.get("/api/approvals", headers={**pat, **PAGE_GET})).json()["approvals"][0]
    assert card["max_risk"] == "high" and card["approve_in_s"] == 1.5
    early = await http.post(url, json={"approved": True}, headers={**pat, **PAGE})
    assert early.status_code == 409 and error_of(early)["type"] == "too_early"
    await fake.advance(1.4)
    assert (await http.post(url, json={"approved": True}, headers={**pat, **PAGE})).status_code == 409
    # Another person's session has its own clock: what pat saw, sam has not.
    assert (await http.post(url, json={"approved": True}, headers={**sam, **PAGE})).status_code == 409
    await fake.advance(0.2)
    assert job.state is JobState.PENDING_APPROVAL
    ok = await http.post(url, json={"approved": True}, headers={**pat, **PAGE})
    assert ok.status_code == 200 and ok.json()["approver"] == "pat"
    await job.wait(10)
    assert job.state is JobState.SUCCEEDED


async def test_a_high_risk_request_can_be_denied_at_once(
    lab: Lab, app: Any, http: httpx2.AsyncClient
) -> None:
    app.state.console.presence.enter()
    job = await pending_request(lab, "hs_1", "self_destruct")
    approval_id = lab.approvals.pending()[0].id
    denied = await http.post(f"/api/approvals/{approval_id}", json={"approved": False}, headers=BEARER)
    assert denied.status_code == 200 and denied.json()["outcome"] == "denied"
    await job.wait(10)
    assert job.state is JobState.DENIED


async def test_an_expired_request_cannot_be_answered() -> None:
    lab = new_lab(approval_timeout_s=1.0)  # long enough to be seen pending on a slow machine
    async with lab:
        app = build(lab)
        try:
            app.state.console.presence.enter()
            async with client_for(app) as http:
                job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=MODEL)
                await until(lambda: bool(lab.approvals.pending()))
                approval_id = lab.approvals.pending()[0].id
                await job.wait(10)
                assert job.state is JobState.DENIED and job.error["code"] == "approval_timeout"
                late = await http.post(
                    f"/api/approvals/{approval_id}", json={"approved": True}, headers=BEARER
                )
                assert late.status_code == 404 and error_of(late)["type"] == "unknown_approval"
        finally:
            await app.state.console.aclose()


# -- bodies, unknown paths, the page ------------------------------------------------------------------------


async def test_bodies_are_bounded_json_objects(lab: Lab, http: httpx2.AsyncClient) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        # No Content-Length: the size is only known while reading.
        yield b'{"note": "'
        for _ in range(70):
            yield b"x" * 1024
        yield b'", "acknowledged": true}'

    headers = {**BEARER, "content-type": "application/json"}
    lab.estop.engage("test", "pat")
    big = await http.post("/api/estop/reset", content=chunks(), headers=headers)
    assert big.status_code == 413 and error_of(big)["type"] == "body_too_large"
    declared = await http.post(
        "/api/estop/reset", content=b"{}", headers={**headers, "content-length": "70000"}
    )
    assert declared.status_code == 413
    for content, kind in (
        (b"{", "malformed_json"),
        (b"\xff\xfe", "malformed_json"),
        (b"[]", "not_an_object"),
        (b'"text"', "not_an_object"),
        (b"null", "not_an_object"),
    ):
        refused = await http.post("/api/estop/reset", content=content, headers=headers)
        assert refused.status_code == 400 and error_of(refused)["type"] == kind, content[:10]
    deep = await http.post("/api/estop/reset", content=b"[" * 30000 + b"]" * 30000, headers=headers)
    assert deep.status_code == 400 and error_of(deep)["type"] in ("malformed_json", "not_an_object")
    assert lab.estop.engaged


async def test_unknown_endpoints_and_methods_answer_in_the_api_s_own_shape(http: httpx2.AsyncClient) -> None:
    for path in ("/api", "/api/", "/api/nothing", "/api/devices", "/api/devices/hs_1/explode"):
        missing = await http.get(path, headers=BEARER)
        assert missing.status_code == 404 and error_of(missing)["type"] == "unknown_endpoint", path
    wrong = await http.get("/api/estop", headers=BEARER)
    assert wrong.status_code in (404, 405) and error_of(wrong)
    assert (await http.post("/api/lab", json={}, headers=BEARER)).status_code in (404, 405)


async def test_the_page_and_nothing_but_the_page_is_served(http: httpx2.AsyncClient) -> None:
    page = await http.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "no-store"
    assert (await http.get("/index.html")).text == page.text
    assert (await http.head("/")).status_code == 200
    for path in (
        "/../app.py",
        "/..%2Fapp.py",
        "/%2e%2e/app.py",
        "/app.py",
        "/static/index.html",
        "/.hidden.js",
        "/index.html/",
        "/a\\b.js",
        "/no-such-file.js",
    ):
        response = await http.get(path)
        assert response.status_code == 404, path
        assert error_of(response)["type"] == "not_found"


# -- the lab's event stream, presence, shutdown: over a real socket ---------------------------------------------


class EventReader:
    """Reads a ``text/event-stream`` response message by message."""

    def __init__(self, response: httpx2.Response) -> None:
        self._lines = response.aiter_lines()

    async def next(self, timeout_s: float = 10.0) -> dict[str, Any]:
        """The next message: ``{"event", "id"?, "data"}``, or ``{"comment": text}``; ``{}`` when the stream ended."""
        message: dict[str, Any] = {}
        async with asyncio.timeout(timeout_s):
            async for line in self._lines:
                if not line:
                    if message:
                        return message
                    continue
                if line.startswith(":"):
                    if not message:
                        return {"comment": line[1:].strip()}
                    continue
                name, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                message[name] = json.loads(value) if name == "data" else value
        return message

    async def until(self, event: str, timeout_s: float = 10.0) -> dict[str, Any]:
        while True:
            message = await self.next(timeout_s)
            assert message, f"the stream ended before {event!r}"
            if message.get("event") == event:
                return message


@contextlib.asynccontextmanager
async def serving(app: Any) -> AsyncIterator[tuple[ConsoleServer, httpx2.AsyncClient]]:
    server = ConsoleServer(app, host="127.0.0.1", port=0, shutdown_grace_s=1.0)
    info = await server.start()
    try:
        async with httpx2.AsyncClient(base_url=info.url, trust_env=False, timeout=5.0) as client:
            yield server, client
    finally:
        await server.stop()


def served(lab: Lab, fake: FakeTime | None = None, **options: Any) -> Any:
    return build(lab, fake, allowed_hosts=default_allowed_hosts("127.0.0.1", 0), **options)


def tasks_now() -> set[asyncio.Task[Any]]:
    return {task for task in asyncio.all_tasks() if not task.done()}


@contextlib.asynccontextmanager
async def watching(app: Any) -> AsyncIterator[tuple[httpx2.AsyncClient, httpx2.Response, EventReader]]:
    """A served console with a program's event stream open on it."""
    async with (
        serving(app) as (_server, client),
        client.stream("GET", "/api/events", headers=BEARER) as response,
    ):
        yield client, response, EventReader(response)


async def test_the_event_stream_says_hello_then_follows_the_lab(lab: Lab, fake: FakeTime) -> None:
    async with watching(served(lab, fake)) as (client, response, reader):
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-store"
        hello = await reader.next()
        assert hello["event"] == "hello"
        assert hello["data"]["data"]["status"]["lab"] == "test lab"
        assert hello["data"]["data"]["operator"] == "operator"
        stopped = await client.post("/api/devices/hs_1/stop", json={}, headers=BEARER)
        assert stopped.status_code == 200
        lab.events.publish("test.ping", {"text": "<script>alert(1)</script>\nevent: forged"})
        ping = await reader.until("test.ping")
        assert int(ping["id"]) == ping["data"]["seq"]
        assert ping["data"]["data"]["text"] == "<script>alert(1)</script>\nevent: forged"


async def test_a_stream_that_falls_behind_is_told_to_resync(lab: Lab, fake: FakeTime) -> None:
    async with watching(served(lab, fake)) as (_client, _response, reader):
        assert (await reader.next())["event"] == "hello"
        for n in range(1100):  # more than a subscriber's queue holds, without letting it read
            lab.events.publish("test.flood", {"n": n})
        resync = await reader.until("resync")
        assert resync["data"]["data"]["dropped"] > 0
        assert resync["data"]["data"]["status"]["lab"] == "test lab"


async def test_quiet_streams_get_a_heartbeat(lab: Lab, fake: FakeTime) -> None:
    app = served(lab, fake, heartbeat_s=0.05)
    async with serving(app) as (_server, client):
        signed = await client.post(
            "/api/session", json={"token": TOKEN, "operator": "pat"}, headers={"origin": app_origin(client)}
        )
        cookie = {"cookie": f"labmux_session={signed.cookies['labmux_session']}"}
        client.cookies.clear()
        async with client.stream("GET", "/api/events", headers={**cookie, **PAGE_GET}) as response:
            assert response.status_code == 200
            reader = EventReader(response)
            assert (await reader.next())["data"]["data"]["operator"] == "pat"
            assert await reader.next() == {"comment": "keep-alive"}


def app_origin(client: httpx2.AsyncClient) -> str:
    return str(client.base_url).rstrip("/")


async def test_presence_follows_the_event_streams_with_a_grace_period(lab: Lab, fake: FakeTime) -> None:
    app = served(lab, fake)
    presence: Presence = app.state.console.presence
    async with serving(app) as (_server, client):
        assert lab.approvals.channels == [] and not presence.attached
        async with client.stream("GET", "/api/events", headers=BEARER) as response:
            await EventReader(response).next()
            assert presence.attached and presence.watchers == 1
            assert lab.approvals.channels == ["console"]
            # While attached, a request that needs an operator waits for one.
            job = await pending_request(lab, "hs_1", "start_mixing", {"speed_rpm": 300})
        await until(lambda: presence.watchers == 0)
        assert presence.attached  # a page that reloads has not left
        await fake.advance(9)
        assert lab.approvals.channels == ["console"]
        async with client.stream("GET", "/api/events", headers=BEARER) as response:
            await EventReader(response).next()  # back within the grace period
            await fake.advance(20)
            assert presence.attached
        await until(lambda: presence.watchers == 0)
        await fake.advance(10)
        assert not presence.attached and lab.approvals.channels == []
        assert [r["event"] for r in lab.audit.recent(500) if r["event"].startswith("console.")][-2:] == [
            "console.attached",
            "console.detached",
        ]
        # The request already waiting goes on waiting (it expires on its own); a new one fails at once.
        assert job.state is JobState.PENDING_APPROVAL
        refused = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=MODEL)
        await refused.wait(10)
        assert refused.state is JobState.DENIED and refused.error["code"] == "approval_unavailable"


async def test_a_head_request_on_an_event_stream_is_not_somebody_watching(
    app: Any, http: httpx2.AsyncClient
) -> None:
    response = await http.head("/api/events", headers=BEARER)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert not app.state.console.presence.attached and app.state.console.presence.watchers == 0


async def test_presence_on_its_own(lab: Lab, fake: FakeTime) -> None:
    changes: list[bool] = []
    idle: list[float] = []
    presence = Presence(
        lab.approvals,
        grace_s=10,
        unattended_s=30,
        on_change=changes.append,
        on_unattended=idle.append,
        clock=fake,
        sleep=fake.sleep,
    )
    try:
        assert not presence.unattended
        presence.arm()  # a chat turn starts with nobody there: the countdown runs from the start
        await fake.advance(29)
        assert idle == [] and not presence.unattended
        await fake.advance(1)
        assert idle == [30.0] and presence.unattended
        with presence.watching():
            assert presence.attached and changes == [True] and presence.idle_s == 0.0
            with presence.watching():
                assert presence.watchers == 2
            assert presence.attached
        await fake.advance(10)
        assert changes == [True, False] and not presence.attached
        await fake.advance(20)
        assert idle == [30.0, 30.0]
    finally:
        await presence.close()
    assert lab.approvals.channels == []
    presence.enter()  # a closed presence attaches nothing
    assert not presence.attached


async def test_shutting_down_ends_open_streams_promptly_and_leaves_no_task(lab: Lab, fake: FakeTime) -> None:
    before = tasks_now()
    app = served(lab, fake)
    server = ConsoleServer(app, host="127.0.0.1", port=0, shutdown_grace_s=1.0)
    info = await server.start()
    async with (
        httpx2.AsyncClient(base_url=info.url, trust_env=False, timeout=5.0) as client,
        client.stream("GET", "/api/events", headers=BEARER) as response,
    ):
        reader = EventReader(response)
        await reader.next()
        assert app.state.console.presence.attached
        loop = asyncio.get_running_loop()
        started = loop.time()
        stopping = asyncio.ensure_future(server.stop())
        assert await reader.next() == {}  # the stream ends
        await asyncio.wait_for(stopping, 3.0)
        assert loop.time() - started < 1.5
    assert not app.state.console.presence.attached and lab.approvals.channels == []
    await settle()
    assert tasks_now() - before == set()


async def test_run_console_reports_where_it_is_and_stops_when_cancelled(lab: Lab) -> None:
    before = tasks_now()
    app = served(lab)
    seen: list[Any] = []
    serving_task = asyncio.ensure_future(run_console(app, host="127.0.0.1", port=0, ready=seen.append))
    await until(lambda: bool(seen))
    info = seen[0]
    assert info.url == f"http://127.0.0.1:{info.port}" and info.port_changed
    assert info.sign_in_url("a/b+c") == f"{info.url}/#token=a%2Fb%2Bc"
    async with httpx2.AsyncClient(base_url=info.url, trust_env=False) as client:
        assert (await client.get("/api/status", headers=BEARER)).status_code == 200
        # The console answers under the port it bound, not under the one it was told.
        assert (await client.get("/api/status", headers={**BEARER, "host": "127.0.0.1:0"})).status_code == 421
    serving_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving_task
    await settle()
    assert tasks_now() - before == set()


async def test_a_taken_port_is_an_error_with_a_hint_unless_a_fallback_is_allowed(lab: Lab) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        app = build(lab, allowed_hosts=default_allowed_hosts("127.0.0.1", port))
        try:
            with pytest.raises(ConfigurationError) as caught:
                await ConsoleServer(app, port=port).start()
            assert caught.value.hint and "port" in caught.value.hint
            server = ConsoleServer(app, port=port, port_fallback=True)
            info = await server.start()
            try:
                assert info.port != port and info.requested_port == port and info.port_changed
                assert f"127.0.0.1:{info.port}" in app.state.console.policy.allowed_hosts
                assert f"127.0.0.1:{port}" not in app.state.console.policy.allowed_hosts
            finally:
                await server.stop()
        finally:
            await app.state.console.aclose()


def test_the_usual_allowed_hosts() -> None:
    assert default_allowed_hosts("127.0.0.1", 8765) == ["127.0.0.1:8765", "localhost:8765"]
    assert default_allowed_hosts("localhost", 8765) == ["127.0.0.1:8765", "localhost:8765"]
    assert default_allowed_hosts("0.0.0.0", 9000) == ["127.0.0.1:9000", "localhost:9000"]
    assert default_allowed_hosts("::1", 8765) == ["[::1]:8765", "127.0.0.1:8765", "localhost:8765"]
    assert default_allowed_hosts("192.168.1.20", 80) == ["192.168.1.20:80", "192.168.1.20"]


async def test_create_app_refuses_what_cannot_be_safe(lab: Lab) -> None:
    with pytest.raises(ConfigurationError):
        create_app(lab, Toolset(lab), operator_token="short", allowed_hosts=[HOST])
    with pytest.raises(ConfigurationError):
        create_app(lab, Toolset(lab), operator_token=TOKEN, allowed_hosts=["0.0.0.0:8765"])
    other = make_lab()
    with pytest.raises(ConfigurationError):
        create_app(lab, Toolset(other), operator_token=TOKEN, allowed_hosts=[HOST])


# -- no secret leaves the console -----------------------------------------------------------------------------


async def test_no_token_cookie_or_authorization_header_appears_anywhere(
    lab: Lab, fake: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    app = served(lab, fake)
    seen: list[str] = []
    async with serving(app) as (_server, client):
        origin = {"origin": app_origin(client)}
        signed = await client.post("/api/session", json={"token": TOKEN, "operator": "pat"}, headers=origin)
        session_id = signed.cookies["labmux_session"]
        client.cookies.clear()
        cookie = {"cookie": f"labmux_session={session_id}"}
        seen.append(signed.text)
        async with client.stream(
            "GET", "/api/events", headers={**cookie, "sec-fetch-site": "same-origin"}
        ) as stream:
            reader = EventReader(stream)
            seen.append(json.dumps(await reader.next()))
            job = await pending_request(lab, "hs_1", "start_mixing", {"speed_rpm": 300})
            for response in (
                await client.post(
                    "/api/session", json={"token": TOKEN + "x", "operator": "pat"}, headers=origin
                ),
                await client.post("/api/session", json={"token": TOKEN, "operator": "<x>"}, headers=origin),
                await client.get("/api/status", headers={"authorization": f"Bearer {TOKEN}x"}),
                await client.get("/api/session", headers={**cookie, "sec-fetch-site": "same-origin"}),
                await client.get("/api/status", headers=BEARER),
                await client.get("/api/approvals", headers=BEARER),
                await client.get("/api/audit?limit=500", headers=BEARER),
                await client.post(
                    f"/api/approvals/{lab.approvals.pending()[0].id}",
                    json={"approved": True},
                    headers={**cookie, **origin},
                ),
                await client.post("/api/estop", json={"reason": "test"}, headers=BEARER),
                await client.get("/api/jobs", headers=BEARER),
            ):
                seen.append(response.text)
            await job.wait(10)
            while message := await reader.next():
                seen.append(json.dumps(message))
                if message.get("event") == "estop.engaged":
                    break
            out = await client.request("DELETE", "/api/session", json={}, headers={**cookie, **origin})
            seen.append(out.text)
    seen.append(json.dumps(lab.audit.recent(500)))
    # The server's side of the log: labmux, the web server, the framework (not the test's own HTTP client).
    server_side = [r for r in caplog.records if r.name.split(".")[0] in ("labmux", "uvicorn", "starlette")]
    assert server_side  # uvicorn says it started and stopped
    seen.extend(record.getMessage() for record in server_side)
    seen.extend(str(record.args) for record in server_side)
    everything = "\n".join(seen)
    assert "approval.granted" in everything and "pat" in everything  # the search did look at something
    for secret in (TOKEN, session_id, f"Bearer {TOKEN}"):
        assert secret not in everything, secret


# -- findings of the security review: each of these failed before its fix ---------------------------------------


async def signed_in_page(client: httpx2.AsyncClient, name: str = "pat") -> dict[str, str]:
    """Sign in over the socket as the page does; returns the cookie header."""
    signed = await client.post(
        "/api/session", json={"token": TOKEN, "operator": name}, headers={"origin": app_origin(client)}
    )
    assert signed.status_code == 200, signed.text
    cookie = {"cookie": f"labmux_session={signed.cookies['labmux_session']}"}
    client.cookies.clear()
    return cookie


async def test_a_page_that_is_open_keeps_its_session_and_its_stop_button(lab: Lab, fake: FakeTime) -> None:
    """A quiet night: no lab event, so no request from the page, for longer than the idle limit."""
    app = served(lab, fake, heartbeat_s=0.02)
    async with serving(app) as (_server, client):
        cookie = await signed_in_page(client)
        idle = await signed_in_page(client, "sam")  # signed in, but its page was closed
        async with client.stream("GET", "/api/events", headers={**cookie, **PAGE_GET}) as response:
            reader = EventReader(response)
            assert (await reader.next())["event"] == "hello"
            for _ in range(14):  # fourteen hours, a keep-alive now and then
                fake.now += 3600
                assert await reader.next() == {"comment": "keep-alive"}
            origin = {"origin": app_origin(client)}
            gone = await client.post("/api/estop", json={}, headers={**idle, **origin})
            assert gone.status_code == 401 and not lab.estop.engaged
            stop = await client.post("/api/estop", json={"reason": "x"}, headers={**cookie, **origin})
            assert stop.status_code == 200 and lab.estop.engaged


async def test_signing_out_ends_the_event_streams_of_that_session(lab: Lab, fake: FakeTime) -> None:
    app = served(lab, fake, heartbeat_s=0.02)
    presence: Presence = app.state.console.presence
    async with serving(app) as (_server, client):
        cookie = await signed_in_page(client)
        other = await signed_in_page(client, "sam")
        watch = {**cookie, **PAGE_GET}
        async with (
            client.stream("GET", "/api/events", headers=watch) as first,
            client.stream("GET", "/api/events", headers=watch) as second_tab,
            client.stream("GET", "/api/events", headers={**other, **PAGE_GET}) as sams,
        ):
            readers = [EventReader(first), EventReader(second_tab), EventReader(sams)]
            for reader in readers:
                assert (await reader.next())["event"] == "hello"
            assert presence.watchers == 3
            out = await client.request(
                "DELETE", "/api/session", json={}, headers={**cookie, "origin": app_origin(client)}
            )
            assert out.status_code == 200
            await until(lambda: presence.watchers == 1)  # both tabs of pat are gone; sam still watches
            lab.events.publish("test.after_signout", {})
            assert (await readers[2].until("test.after_signout"))["event"] == "test.after_signout"
            for reader in readers[:2]:
                while message := await reader.next():
                    assert message.get("event") != "test.after_signout"
        again = await client.get("/api/events", headers=watch)
        assert again.status_code == 401


async def test_a_session_that_was_pushed_out_takes_its_stream_with_it(lab: Lab, fake: FakeTime) -> None:
    app = served(lab, fake, heartbeat_s=0.02)
    console = app.state.console
    async with serving(app) as (_server, client):
        cookie = await signed_in_page(client)
        async with client.stream("GET", "/api/events", headers={**cookie, **PAGE_GET}) as response:
            reader = EventReader(response)
            assert (await reader.next())["event"] == "hello"
            console.sessions.clear()  # what expiry and the limit on sessions do to one session
            while await reader.next():
                pass  # keep-alives already on their way; then the stream ends
            await until(lambda: console.presence.watchers == 0)


async def test_a_stop_is_carried_out_even_if_its_body_never_arrives(
    lab: Lab, fake: FakeTime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("labmux.web.app._STOP_BODY_S", 0.05)
    app = served(lab, fake)
    async with serving(app) as (server, _client):
        assert server.info is not None
        port = server.info.port
        head = (
            f"POST /api/estop HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {TOKEN}\r\n"
            "Content-Type: application/json\r\nContent-Length: 40\r\n\r\n{"
        ).encode()
        # 1. the sender goes away before the body is complete
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(head)
        await writer.drain()
        writer.close()
        await until(lambda: bool(lab.estop.engaged))
        await lab.reset_emergency_stop(operator="pat", note="test")
        # 2. the sender stays and sends nothing more: the stop does not wait for it
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(head)
            await writer.drain()
            await until(lambda: bool(lab.estop.engaged))
            async with asyncio.timeout(10):
                assert (await reader.readline()).startswith(b"HTTP/1.1 200")
        finally:
            writer.close()


def nested(levels: int) -> Any:
    value: Any = "bottom"
    for _ in range(levels):
        value = {"a": [value]}
    return value


async def test_deeply_nested_data_does_not_end_the_event_stream(lab: Lab, fake: FakeTime) -> None:
    """Tool arguments and results are written by models and instruments; the encoder used to give up on them."""
    async with watching(served(lab, fake)) as (client, _response, reader):
        assert (await reader.next())["event"] == "hello"
        lab.events.publish("test.deep", {"value": nested(3000), "flat": 1.5})
        deep = await reader.until("test.deep")
        text = json.dumps(deep)
        assert "(nested too deeply to be shown)" in text and "bottom" not in text
        assert deep["data"]["data"]["flat"] == 1.5
        lab.events.publish("test.shallow", {"value": nested(10)})
        shallow = await reader.until("test.shallow")
        assert "bottom" in json.dumps(shallow)
        assert (await client.get("/api/status", headers=BEARER)).status_code == 200


async def test_an_event_stream_ends_when_the_lab_closes_its_event_bus(lab: Lab, fake: FakeTime) -> None:
    """It used to answer with keep-alives as fast as they could be written, while counting as a watcher."""
    app = served(lab, fake, heartbeat_s=5.0)
    presence: Presence = app.state.console.presence
    async with watching(app) as (_client, _response, reader):
        assert (await reader.next())["event"] == "hello"
        lab.events.close()
        assert await reader.next() == {}  # the stream ended, without a flood before its end
        await until(lambda: presence.watchers == 0)


async def test_a_closing_lab_says_so_on_the_stream_and_the_stream_ends(fake: FakeTime) -> None:
    lab = new_lab(stop_timeout_s=0.05)
    await lab.start()
    app = served(lab, fake, heartbeat_s=5.0)
    async with watching(app) as (_client, _response, reader):
        assert (await reader.next())["event"] == "hello"
        await lab.close()
        stopped = await reader.until("lab.stopped")
        assert stopped["data"]["data"]["lab"] == lab.name
        assert await reader.next() == {}  # and then nothing: the stream ended


async def test_a_reset_that_cannot_be_recorded_leaves_the_stop_engaged_and_says_so(
    lab: Lab, http: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = {**(await sign_in(http, "kim")), **PAGE}
    assert (await http.post("/api/estop", json={"reason": "smoke"}, headers=page)).status_code == 200

    async def unrecorded(**_: Any) -> None:
        raise AuditError("the emergency stop was not reset and stays engaged: disk full", hint="Free space.")

    monkeypatch.setattr(lab, "reset_emergency_stop", unrecorded)
    refused = await http.post(
        "/api/estop/reset", json={"note": "checked", "acknowledged": True}, headers=page
    )
    assert refused.status_code == 503
    error = error_of(refused)
    assert error["type"] == "audit_unavailable" and error["hint"] == "Free space."
    assert error["message"].startswith("the emergency stop is STILL ENGAGED: ")
    assert error["details"]["emergency_stop"]["engaged"] is True and lab.estop.engaged


def test_a_rate_limit_says_when_to_come_back() -> None:
    from labmux.web.app import _lab_error

    throttled = RateLimitedError(
        "too many refusals", hint="Wait.", details={"scope": "refusals", "limit": 60, "retry_after_s": 12.2}
    )
    response = _lab_error(throttled)
    assert response.status_code == 429 and response.headers["retry-after"] == "13"
    body = json.loads(bytes(response.body))
    assert body["error"]["type"] == "rate_limited" and body["error"]["details"]["scope"] == "refusals"
    busy = _lab_error(RateLimitedError("busy", hint="Wait.", details={"scope": "session", "limit": 10}))
    assert busy.status_code == 429 and "retry-after" not in busy.headers


async def test_the_session_says_whether_automations_can_be_saved(lab: Lab, tmp_path: Any) -> None:
    from labmux.automations import AutomationStore

    for store, expected in ((None, False), (AutomationStore(tmp_path), True)):
        app = build(lab, automations=store)
        try:
            async with client_for(app) as client:
                body = (await client.get("/api/session", headers=BEARER)).json()
                assert body["automations"] is expected
        finally:
            await app.state.console.aclose()
