"""Regression tests for the core follow-ups F1-F16 (found by the front-end, driver and docs reviews).

Each test names the follow-up it covers.  They test through the public API: ``Lab``, ``Toolset``,
``labmux.config`` and the safety modules.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any, ClassVar

import pytest

from conftest import Approver, make_lab
from labmux import (
    CallContext,
    Capability,
    Device,
    DeviceState,
    Job,
    JobState,
    Lab,
    Q,
    Risk,
    SafetyPolicy,
    command,
)
from labmux.audit import AuditLog, _jsonable
from labmux.config import AgentConfig, StatePaths, _applicable, build_lab, load_config, state_paths
from labmux.declarative import load_driver
from labmux.errors import (
    ApprovalAlreadyDecidedError,
    ApprovalDeniedError,
    CommunicationError,
    ConfigurationError,
    InvalidParametersError,
    LabmuxError,
    RateLimitedError,
)
from labmux.events import EventBus
from labmux.history import fingerprint
from labmux.registry import Registry
from labmux.safety.approval import (
    ApprovalBroker,
    ApprovalDecision,
    ApprovalItem,
    ApprovalRequest,
    format_call,
    show_value,
)
from labmux.safety.lock import exposure, private_dir, private_file
from labmux.safety.rules import driver_maturity
from labmux.schema import SchemaValidator, apply_defaults, json_safe, value_excerpt
from labmux.testing import check_driver, static_findings
from labmux.tools import Toolset
from labmux.transports.base import excerpt
from labmux.transports.emulated import EmulatedTransport, Emulator, LineEmulator
from toys import ToyScale

pytestmark = pytest.mark.anyio


# ----------------------------------------------------------------------
# F1: a caller waits for a decision only on an approval it answers itself

#: How long an approval waits for its decision here - nobody decides - and how soon a caller that
#: must not wait for it gets its answer (after its own wait_s of 0.1 s): far apart, so that a busy
#: computer cannot make the one look like the other.
APPROVAL_WAIT_S = 30.0
RETURNS_WITHIN_S = 5.0


async def test_f1_duplicate_does_not_wait_for_somebody_elses_decision() -> None:
    lab = make_lab(SafetyPolicy(approval_timeout_s=APPROVAL_WAIT_S))
    async with lab:
        lab.approvals.attach_channel("console")
        first = CallContext(actor="a", session_id="s1", request_id="r-a", approver=None)
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=first, wait_s=0.05)
        assert job.state is JobState.PENDING_APPROVAL
        asked = Approver(True)
        second = CallContext(actor="a", session_id="s1", request_id="r-b", approver=asked)
        notes: dict[str, object] = {}
        started = time.monotonic()
        again = await lab.execute(
            "hs_1", "start_mixing", {"speed_rpm": 500}, ctx=second, wait_s=0.1, notes=notes
        )
        took = time.monotonic() - started
        assert again is job and notes.get("duplicate_of_pending")
        assert took < RETURNS_WITHIN_S
        assert again.state is JobState.PENDING_APPROVAL
        assert asked.requests == []  # the approval is the first caller's, not this one's


async def test_f1_replay_does_not_wait_for_the_decision() -> None:
    lab = make_lab(SafetyPolicy(approval_timeout_s=APPROVAL_WAIT_S))
    async with lab:
        lab.approvals.attach_channel("console")
        first = CallContext(actor="a", session_id="s1", request_id="same", approver=None)
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=first, wait_s=0.05)
        asked = Approver(True)
        retry = CallContext(actor="a", session_id="s1", request_id="same", approver=asked)
        notes: dict[str, object] = {}
        started = time.monotonic()
        again = await lab.execute(
            "hs_1", "start_mixing", {"speed_rpm": 500}, ctx=retry, wait_s=0.1, notes=notes
        )
        assert again is job and notes.get("replayed")
        assert time.monotonic() - started < RETURNS_WITHIN_S
        assert asked.requests == []


async def test_f1_own_approval_is_still_waited_for() -> None:
    lab = make_lab()
    async with lab:
        asked = Approver(True)
        ctx = CallContext(actor="a", session_id="s1", approver=asked, approver_trust="operator")
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=ctx, wait_s=1.0)
        assert len(asked.requests) == 1
        assert job.state is JobState.SUCCEEDED


async def test_f1_protocol_duplicate_through_the_tools_returns_after_its_own_wait() -> None:
    lab = make_lab(SafetyPolicy(approval_timeout_s=APPROVAL_WAIT_S))
    async with lab:
        lab.approvals.attach_channel("console")
        tools = Toolset(lab)
        steps = [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 400}}]
        first = CallContext(actor="a", session_id="s1", approver=None)
        result = await tools.call("run_protocol", {"name": "p", "steps": steps, "wait_s": 0.05}, first)
        assert result.data["status"] == "pending_approval"
        asked = Approver(True)
        second = CallContext(actor="a", session_id="s1", approver=asked)
        started = time.monotonic()
        again = await tools.call("run_protocol", {"name": "p", "steps": steps, "wait_s": 0.1}, second)
        assert time.monotonic() - started < RETURNS_WITHIN_S
        assert again.data["duplicate_of_pending"] is True
        assert again.data["job_id"] == result.data["job_id"]
        assert asked.requests == []


# ----------------------------------------------------------------------
# F10: the digest differs for every request, and only the deciding person sees it


def _request(**overrides: object) -> ApprovalRequest:
    item = ApprovalItem(
        device_id="hs_1",
        device_name="Heater-shaker",
        command="start_mixing",
        params={"speed_rpm": 500},
        risk="high",
        reasons=("r",),
    )
    fields: dict[str, Any] = {
        "kind": "command",
        "title": "hs_1.start_mixing",
        "items": [item],
        "actor": "a",
        "source": "test",
        "job_id": None,
        "timeout_s": 60,
    }
    fields.update(overrides)
    return ApprovalRequest.new(**fields)


def test_f10_identical_content_has_a_different_digest_per_request() -> None:
    digests = {_request().digest for _ in range(50)}
    assert len(digests) == 50
    for digest in digests:
        assert re.fullmatch(r"[0-9a-f]{8}", digest)


def test_f10_digest_is_stable_for_a_request_and_binds_its_content() -> None:
    request = _request()
    shown = request.digest
    assert request.digest == shown == request.to_dict()["digest"]
    assert f"digest {shown}" in request.render()
    assert "_nonce" not in request.to_dict() and "nonce" not in repr(request)
    request.items[0].params["speed_rpm"] = 2000
    assert request.digest != shown
    # Knowing the id and the content is not enough to work it out.
    content = json.dumps(
        [request.id, request.kind, [["hs_1", "start_mixing", {"speed_rpm": 2000}]], []], sort_keys=True
    )
    assert hashlib.sha256(content.encode()).hexdigest()[:8] != request.digest


async def test_f10_altered_request_is_still_void() -> None:
    lab = make_lab()
    async with lab:

        async def tamper(request: ApprovalRequest) -> ApprovalDecision:
            request.items[0].params["speed_rpm"] = 1999
            return ApprovalDecision(True, "pat", "test")

        ctx = CallContext(actor="a", approver=tamper, approver_trust="operator")
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=ctx, wait_s=1.0)
        assert job.state is JobState.DENIED or job.state is JobState.FAILED
        assert "changed while it was being answered" in str(job.error)


async def test_f10_model_facing_status_does_not_show_the_digest() -> None:
    lab = make_lab()
    async with lab:
        lab.approvals.attach_channel("console")
        tools = Toolset(lab)
        ctx = CallContext(actor="a", session_id="s1")
        await tools.call("execute_command", {"device_id": "hs_1", "command": "home", "wait_s": 0}, ctx)
        status = await tools.call("get_lab_status", {}, ctx)
        pending = status.data["pending_approvals"]
        assert pending and all("digest" not in entry for entry in pending)
        assert "approval_id" in pending[0]
        # The operator's view keeps it.
        assert "digest" in lab.status()["pending_approvals"][0]


# ----------------------------------------------------------------------
# F8: a lab-wide cap on requests waiting for approval


async def test_f8_many_sessions_cannot_bury_the_operators() -> None:
    lab = make_lab()
    assert lab.policy.max_pending_approvals == 20
    async with lab:
        lab.approvals.attach_channel("console")
        for n in range(20):
            ctx = CallContext(actor="m", session_id=f"s{n}")
            job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 500 + n}, ctx=ctx)
            assert job.state is JobState.PENDING_APPROVAL
        late = CallContext(actor="m", session_id="s-late")
        with pytest.raises(RateLimitedError) as refused:
            await lab.submit("hs_1", "start_mixing", {"speed_rpm": 700}, ctx=late)
        assert refused.value.details["scope"] == "lab"
        assert refused.value.details["limit"] == 20
        assert "backlog" in (refused.value.hint or "")
        status = lab.status()
        assert status["pending_approval_count"] == 20
        # What needs no approval still runs, and so does a stop command.
        reading = await lab.execute("hs_1", "describe_program", {}, ctx=late, wait_s=1.0)
        assert reading.state is JobState.SUCCEEDED
        stop = await lab.execute("hs_1", "stop_mixing", {}, ctx=late, wait_s=1.0)
        assert stop.state is JobState.SUCCEEDED
        # Once the backlog shrinks, the next request is taken.
        await lab.cancel(lab.jobs.active()[0].id, ctx=CallContext(actor="op", operator=True))
        assert lab.status()["pending_approval_count"] == 19
        job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 701}, ctx=late)
        assert job.state is JobState.PENDING_APPROVAL


async def test_f8_cap_applies_to_protocols_and_is_shown_to_the_model() -> None:
    lab = make_lab(SafetyPolicy(max_pending_approvals=1))
    async with lab:
        lab.approvals.attach_channel("console")
        tools = Toolset(lab)
        first = CallContext(actor="m", session_id="a")
        await lab.submit("hs_1", "start_mixing", {"speed_rpm": 500}, ctx=first)
        steps = [{"device": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 400}}]
        other = CallContext(actor="m", session_id="b")
        result = await tools.call("run_protocol", {"name": "p", "steps": steps}, other)
        assert result.is_error and result.data["error"]["code"] == "rate_limited"
        assert result.data["error"]["details"]["scope"] == "lab"
        status = await tools.call("get_lab_status", {}, other)
        assert status.data["pending_approval_count"] == 1


# ----------------------------------------------------------------------
# F11: a lab that is only described creates nothing on disk

_SIM_LAB = "labmux: 1\nlab:\n  name: t\ndevices:\n  scale_1:\n    driver: sim.balance\n"


def _described(config: Path) -> Lab:
    lab = build_lab(config)
    lab.describe()
    lab.status()
    lab.describe_device("scale_1")
    return lab


def test_f11_describing_a_lab_creates_no_state_directory(tmp_path: Path) -> None:
    (tmp_path / "lab.yaml").write_text(_SIM_LAB)
    _described(tmp_path / "lab.yaml")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["lab.yaml"]


def test_f11_describing_a_lab_needs_no_write_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "lab.yaml").write_text(_SIM_LAB)
    real_open = os.open

    def no_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(self))

    def read_only_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", no_mkdir)
    monkeypatch.setattr(os, "open", read_only_open)
    lab = _described(tmp_path / "lab.yaml")
    assert lab.state_dir == tmp_path / ".labmux"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs POSIX permissions, not root")
def test_f11_describing_a_lab_in_a_read_only_directory(tmp_path: Path) -> None:
    (tmp_path / "lab.yaml").write_text(_SIM_LAB)
    tmp_path.chmod(0o555)
    try:
        _described(tmp_path / "lab.yaml")
    finally:
        tmp_path.chmod(0o755)
    assert not (tmp_path / ".labmux").exists()


async def test_f11_starting_the_lab_creates_its_state(tmp_path: Path) -> None:
    (tmp_path / "lab.yaml").write_text(_SIM_LAB)
    lab = build_lab(tmp_path / "lab.yaml")
    assert not (tmp_path / ".labmux").exists()
    async with lab:
        assert (tmp_path / ".labmux" / "estop.json").is_file()
        assert (tmp_path / ".labmux" / "lab.lock").is_file()
    assert (tmp_path / ".labmux" / "audit.jsonl").is_file()


# ----------------------------------------------------------------------
# F6: the state directory is private


@pytest.fixture
def loose_umask() -> Iterator[None]:
    old = os.umask(0o002)
    try:
        yield
    finally:
        os.umask(old)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
async def test_f6_state_directory_and_files_are_private(tmp_path: Path, loose_umask: None) -> None:
    state = tmp_path / "deep" / "state"
    lab = make_lab(
        state_dir=state, audit=AuditLog(state / "audit.jsonl", anchor_path=state / "anchors.jsonl")
    )
    async with lab:
        await lab.emergency_stop("test")
        await lab.reset_emergency_stop(operator="pat")
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    for name in ("estop.json", "lab.lock", "audit.jsonl", "anchors.jsonl"):
        assert stat.S_IMODE((state / name).stat().st_mode) == 0o600, name
    assert not any("can be written by others" in warning for warning in lab.warnings)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
@pytest.mark.parametrize(("mode", "who"), [(0o770, "anyone in group"), (0o777, "anyone on this computer")])
async def test_f6_a_state_directory_others_can_write_is_reported(tmp_path: Path, mode: int, who: str) -> None:
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(mode)
    lab = make_lab(state_dir=state)
    assert not lab.warnings  # building it looks at nothing of this kind
    async with lab:
        (warning,) = [w for w in lab.warnings if "can be written by others" in w]
        assert who in warning
        assert "replace the emergency-stop state and the console address" in warning
        assert lab.status()["warnings"]
    assert stat.S_IMODE(state.stat().st_mode) == mode  # the operator's directory is left as it is


def test_f6_helpers(tmp_path: Path, loose_umask: None) -> None:
    made = private_dir(tmp_path / "a" / "b")
    fd = private_file(made / "f")
    os.close(fd)
    if os.name == "posix":
        assert stat.S_IMODE(made.stat().st_mode) == 0o700
        assert stat.S_IMODE((made / "f").stat().st_mode) == 0o600
        assert exposure(made) is None
        made.chmod(0o750)
        assert exposure(made) is None
        made.chmod(0o730)
        assert "anyone in group" in (exposure(made) or "")
    assert exposure(tmp_path / "missing") is None


# ----------------------------------------------------------------------
# F9: load_config raises ConfigurationError for every file it cannot read


def test_f9_a_file_that_is_not_utf8(tmp_path: Path) -> None:
    path = tmp_path / "lab.yaml"
    path.write_bytes(b'labmux: 1\nlab:\n  name: "caf\xe9"\n')
    with pytest.raises(ConfigurationError, match="not UTF-8") as raised:
        load_config(path)
    assert "UTF-8" in (raised.value.hint or "")


@pytest.mark.parametrize(
    "what", ["missing", "directory", "directory-as-windows-says", "unreadable", "loop", "no-home"]
)
def test_f9_files_that_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    path = tmp_path / "lab.yaml"
    if what.startswith("directory"):
        path = tmp_path
    if what in ("directory-as-windows-says", "unreadable"):
        # Windows refuses to open a directory with "access denied", as for a file one may not read.
        if what == "unreadable":
            path.write_text("labmux: 1\n")

        def denied(self: Path, *args: Any, **kwargs: Any) -> str:
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "read_text", denied)
    elif what == "loop":
        (tmp_path / "a.yaml").symlink_to(tmp_path / "b.yaml")
        (tmp_path / "b.yaml").symlink_to(tmp_path / "a.yaml")
        path = tmp_path / "a.yaml"
    elif what == "no-home":

        def homeless(self: Path) -> Path:
            raise RuntimeError("Could not determine home directory.")

        monkeypatch.setattr(Path, "expanduser", homeless)
    with pytest.raises(ConfigurationError, match="cannot read configuration file") as raised:
        load_config(path)
    assert raised.value.hint
    if what == "missing":
        assert "labmux init" in raised.value.hint
    if what.startswith("directory"):
        assert "not its directory" in raised.value.hint
    if what == "unreadable":
        assert "can read it" in raised.value.hint


# ----------------------------------------------------------------------
# F7: no walker over model- or instrument-written data recurses without bound


def _nested(levels: int, leaf: Any = "x") -> Any:
    value = leaf
    for _ in range(levels):
        value = {"a": value}
    return value


def _depth_of(value: Any) -> int:
    depth = 0
    while isinstance(value, dict):
        value, depth = value["a"], depth + 1
    return depth


def test_f7_json_safe_is_bounded() -> None:
    assert json_safe(_nested(64)) == _nested(64)
    cut = json_safe(_nested(65))
    assert _depth_of(cut) == 64
    for _ in range(64):
        cut = cut["a"]
    assert cut == "(nested too deeply)"
    deep = json_safe(_nested(2000, float("nan")))
    assert _depth_of(deep) == 64
    assert json_safe([[[float("inf")]]]) == [[[None]]]


def test_f7_other_walkers_survive_deep_data() -> None:
    deep = _nested(2000)
    found = SchemaValidator({"type": "object"}, where="x").violations(deep)
    assert [v["rule"] for v in found] == ["depth"]
    with pytest.raises(InvalidParametersError, match="nested more than 64 levels"):
        apply_defaults({"type": "object"}, deep)
    assert fingerprint(deep) == fingerprint(_nested(2000))
    assert show_value(_nested(100)).startswith('{"a": ')
    assert "a=" in format_call("d", "c", _nested(100), {})
    assert json.loads(json.dumps(_jsonable(deep)))  # the audit serialiser bounds itself


async def test_f7_a_deep_request_is_refused_not_crashed() -> None:
    lab = make_lab()
    async with lab:
        with pytest.raises(InvalidParametersError, match="nested more than 64 levels"):
            await lab.submit("hs_1", "describe_program", {"program": _nested(2000)})
        refused = lab.audit.last("command.rejected")
        assert refused is not None and refused["error"]["code"] == "invalid_parameters"
        plan = [{"device": "hs_1", "command": "describe_program", "params": {"program": _nested(2000)}}]
        with pytest.raises(LabmuxError):
            await lab.run_protocol(plan, name="deep")


# ----------------------------------------------------------------------
# F3: what an instrument sent is quoted in bounded form


class _Garbage(Emulator):
    def __init__(self, size: int) -> None:
        self.size = size

    def receive(self, data: bytes) -> bytes:
        return b"\xff\x1b[2J" * (self.size // 5) + b"\n"


async def test_f3_an_undecodable_reply_is_quoted_in_bounded_form() -> None:
    transport = EmulatedTransport(_Garbage(100_000))
    await transport.open()
    try:
        with pytest.raises(CommunicationError) as raised:
            await transport.ask("READ?")
    finally:
        await transport.close()
    message = raised.value.message
    assert len(message) < 1200
    assert "100001 bytes in all; the first 200 shown" in message
    assert "\x1b" not in message and "\\x1b" in message
    assert raised.value.details["bytes"] == 100_001


def test_f3_excerpt() -> None:
    assert excerpt(b"ok\r\n") == "b'ok\\r\\n' (4 bytes)"
    long = excerpt(bytes(range(256)) * 4)
    assert long.endswith("... (1024 bytes in all; the first 200 shown)")
    assert all(ch.isprintable() for ch in long)


# ----------------------------------------------------------------------
# F4: invalid parameters are quoted as an excerpt with their length


def test_f4_schema_messages_quote_an_excerpt() -> None:
    validator = SchemaValidator(
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "maxLength": 10, "pattern": "^[a-z]+$"},
                "tags": {"type": "array", "maxItems": 2, "items": {"type": "string"}},
            },
        },
        where="d.c",
    )
    with pytest.raises(InvalidParametersError) as raised:
        validator.validate({"name": "X" * 100_000, "tags": list(range(5000)), "Y" * 100_000: 1})
    error = raised.value
    assert len(error.message) < 3000
    assert "(100000 characters) is too long" in error.message
    assert "(100000 characters) does not match '^[a-z]+$'" in error.message
    assert "(5000 items" in error.message
    assert len(json.dumps(error.to_dict())) < 20_000
    assert len(error.details["violations"]) == 50
    assert error.details["violations_total"] > 5000
    assert all(len(v["message"]) < 500 for v in error.details["violations"])


async def test_f4_device_resolve_bounds_what_goes_to_the_model_and_the_log() -> None:
    lab = make_lab()
    async with lab:
        tools = Toolset(lab)
        result = await tools.call(
            "execute_command",
            {"device_id": "hs_1", "command": "describe_program", "params": {"program": "X" * 50_000}},
            CallContext(actor="m", session_id="s"),
        )
        assert result.is_error and result.data["error"]["code"] == "invalid_parameters"
        assert len(result.text) < 5000
        assert "(50000 characters) has the wrong type" in result.data["error"]["message"]
        record = lab.audit.last("command.rejected")
        assert record is not None and len(json.dumps(record)) < 5000


def test_f4_value_excerpt() -> None:
    assert value_excerpt("short") == "'short'"
    assert value_excerpt("x" * 81).endswith("... (81 characters)")
    assert value_excerpt(b"\x00" * 100).endswith("... (100 bytes)")
    assert value_excerpt({"k": "v" * 100}).endswith("... (1 item, 109 characters as text)")


# ----------------------------------------------------------------------
# F5 (checked first; already fixed by work package 3): one identify() per connect, and a
# latch persisted by an earlier run is released by an operator's reset


class _CountingScale(ToyScale):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.identified = 0

    async def identify(self) -> dict[str, Any]:
        self.identified += 1
        return {"serial": "S1"}


async def test_f5_identify_is_asked_once_per_connect() -> None:
    lab = Lab("t")
    scale = _CountingScale("scale_1")
    lab.add_device(scale)
    async with lab:
        assert scale.identified == 1
        assert lab.describe_device("scale_1")["identity"] == {"serial": "S1"}


@pytest.mark.parametrize("started", [True, False])
async def test_f5_reset_releases_a_latch_persisted_by_an_earlier_run(tmp_path: Path, started: bool) -> None:
    def lab_on_disk() -> Lab:
        return make_lab(state_dir=tmp_path, audit=AuditLog(tmp_path / "audit.jsonl", fsync=False))

    first = lab_on_disk()
    async with first:
        await first.emergency_stop("smoke in the hood")
    second = lab_on_disk()
    assert second.estop.engaged and second.estop.reason == "smoke in the hood"
    if started:
        async with second:
            await second.reset_emergency_stop(operator="kim", note="checked the hood")
    else:
        await second.reset_emergency_stop(operator="kim", note="checked the hood")
        second.audit.close()  # a lab that is never started is never closed
    assert second.estop.to_dict() == {"engaged": False}
    assert json.loads((tmp_path / "estop.json").read_text()) == {"engaged": False}
    third = lab_on_disk()
    assert not third.estop.engaged and not third.warnings
    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    engaged = [r for r in records if r["event"] == "estop.engaged"]
    reset = [r for r in records if r["event"] == "estop.reset"]
    assert [r["reason"] for r in engaged] == ["smoke in the hood"]
    assert [(r["actor"], r["note"]) for r in reset] == [("kim", "checked the hood")]
    assert "no reason given" not in (tmp_path / "audit.jsonl").read_text()


# ----------------------------------------------------------------------
# F2: the paths of a lab's state, as one public function


@pytest.mark.parametrize("simulate", [False, True])
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"state_dir": "var/state"},
        {
            "state_dir": "/srv/lab-state",
            "audit": {"path": "logs/audit.jsonl", "anchor_path": "/mnt/worm/a.jsonl"},
        },
        {"audit": {"path": "/var/log/labmux/audit.log"}},
    ],
)
def test_f2_state_paths_are_those_build_lab_uses(
    tmp_path: Path, settings: dict[str, Any], simulate: bool
) -> None:
    config, _ = load_config({"labmux": 1, "lab": {"name": "t"}, **settings})
    paths = state_paths(config, tmp_path, simulate=simulate)
    lab = build_lab(config, base_dir=tmp_path, simulate=simulate)
    assert paths == StatePaths(lab.state_dir, lab.audit.path, lab.audit.anchor_path)
    assert paths.state_dir is not None and paths.audit_path is not None and paths.anchor_path is not None
    if simulate:
        assert paths.state_dir.name == "simulated"
        assert ".simulated" in paths.audit_path.name or paths.audit_path.parent == paths.state_dir
    if not settings:
        assert paths == StatePaths(
            tmp_path / ".labmux" / ("simulated" if simulate else ""),
            tmp_path / ".labmux" / ("simulated" if simulate else "") / "audit.jsonl",
            tmp_path / ".labmux" / ("simulated" if simulate else "") / "audit.anchors.jsonl",
        )
    assert not any(tmp_path.iterdir())  # nothing was created


def test_f2_without_a_base_directory_relative_paths_stay_relative() -> None:
    config, _ = load_config({"labmux": 1, "lab": {"name": "t"}})
    assert state_paths(config, None) == StatePaths(None, None, None)
    config, _ = load_config({"labmux": 1, "lab": {"name": "t"}, "state_dir": "s"})
    assert state_paths(config, None) == StatePaths(
        Path("s"), Path("s/audit.jsonl"), Path("s/audit.anchors.jsonl")
    )


# ----------------------------------------------------------------------
# F12: a driver default is passed only to a transport that names the setting


class _Echo(LineEmulator):
    def handle(self, line: str) -> str:
        return "OK"


class _SerialBath(Device):
    driver = "toy.serial_bath"
    transport_kind = "stream"
    transport_defaults: ClassVar[Mapping[str, Any]] = {
        "baudrate": 19200,
        "parity": "N",
        "timeout_s": 3.0,
        "read_termination": "\r",
    }

    async def stop(self) -> None: ...


class _KwTransport(EmulatedTransport):
    """Takes ``**settings`` and passes them on, like a plugin's pipe or socket transport."""

    def __init__(self, *, label: str = "pipe", **settings: Any) -> None:
        super().__init__(_Echo(), **settings)
        self.label = label


class _KwLine(_KwTransport):
    simulated = False  # stands for a real line here; the lab is never started


def _registry() -> Registry:
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "toy.serial_bath", _SerialBath)
    reg.register("transports", "kw_line", _KwLine)
    reg.register("transports", "kw_emulated", _KwTransport)
    return reg


def _bath_lab(kind: str, **section: Any) -> Lab:
    config = {
        "labmux": 1,
        "lab": {"name": "t"},
        "devices": {"bath_1": {"driver": "toy.serial_bath", "transport": {"type": kind, **section}}},
    }
    return build_lab(config, registry=_registry())


def test_f12_kwargs_transport_gets_only_the_defaults_it_names() -> None:
    lab = _bath_lab("kw_line", label="bridge")
    transport = lab.device("bath_1").transport
    assert isinstance(transport, _KwLine) and transport.label == "bridge"
    assert transport.timeout_s == 3.0 and transport.read_termination == "\r"
    (warning,) = [w for w in lab.warnings if "serial line settings" in w]
    assert "baudrate=19200, parity='N'" in warning and "'kw_line'" in warning
    assert "converter" in warning


def test_f12_site_settings_still_win_and_simulated_transports_stay_silent() -> None:
    lab = _bath_lab("kw_emulated", timeout_s=0.5)
    transport = lab.device("bath_1").transport
    assert isinstance(transport, _KwTransport) and transport.timeout_s == 0.5
    assert not any("serial line settings" in w for w in lab.warnings)
    # A setting the site writes that the transport does not have is still the site's mistake.
    with pytest.raises(ConfigurationError, match="baudrat"):
        _bath_lab("kw_line", baudrat=9600)


def test_f12_settings_named_follow_kwargs_down_the_mro() -> None:
    passed, dropped = _applicable(_KwLine, _SerialBath.transport_defaults)
    assert passed == {"timeout_s": 3.0, "read_termination": "\r"}
    assert dropped == {"baudrate": 19200, "parity": "N"}

    class Fixed(_KwTransport):
        def __init__(self, *, timeout_s: float = 1.0) -> None:  # passes nothing else on
            super().__init__(timeout_s=timeout_s)

    passed, dropped = _applicable(Fixed, _SerialBath.transport_defaults)
    assert passed == {"timeout_s": 3.0}
    assert set(dropped) == {"baudrate", "parity", "read_termination"}


# ----------------------------------------------------------------------
# F13: the conformance kit says what is true


class _Spin(Capability):
    """Spin something (a name no standard capability uses: the kit lints capabilities, fix list H10)."""

    capability_id = "toy_spin_f13"

    @command(risk=Risk.MODERATE)
    async def whirl(self, speed_rpm: Annotated[float, Q("rpm", gt=0, le=6000)]) -> None:
        """Spin at the given speed."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_spinning(self) -> None:
        """Stop spinning."""


class _Spinner(_Spin, Device):
    driver = "toy.spinner_f13"
    transport_kind = "stream"

    async def whirl(self, speed_rpm: float) -> None: ...

    async def stop_spinning(self) -> None: ...

    async def stop(self) -> None: ...


async def test_f13_a_driver_without_a_simulator_is_told_what_is_true() -> None:
    report = await check_driver(_Spinner)
    assert not report.simulated
    (warning,) = [f.message for f in report.warnings if "simulator()" in f.message]
    assert "own code was not exercised" in warning
    assert "generic twin" in warning
    assert "simulator() that returns an EmulatedTransport" in warning
    assert "nothing could be run" not in warning


async def test_f13_a_driver_file_is_pointed_to_its_checks() -> None:
    definition = {
        "labmux_driver": 1,
        "driver": "acme.lamp_f13",
        "description": "A lamp.",
        "capabilities": [],
        "transport": {"defaults": {"write_termination": "\n", "read_termination": "\n"}},
        "extensions": {"commands": {"run": {"description": "Switch on.", "risk": "low", "send": "ON"}}},
        "stop": [{"send": "OFF"}],
    }
    without = await check_driver(load_driver(definition))
    (warning,) = [f.message for f in without.warnings if "simulator()" in f.message]
    assert "add a 'checks:' section" in warning and "labmux check" in warning
    with_checks = {**definition, "checks": [{"call": "run", "exchange": [["ON", None]]}]}
    report = await check_driver(load_driver(with_checks))
    (warning,) = [f.message for f in report.warnings if "simulator()" in f.message]
    assert "Its entry under 'checks:' is replayed against its own code by 'labmux check'" in warning


def test_f13_narrowing_words_an_exclusive_minimum_as_describe_device_does() -> None:
    (finding,) = [f for f in static_findings(_Spinner) if "accepts the whole range" in f.message]
    assert "(above 0 to 6000)" in finding.message
    spec = _Spinner("s", transport=EmulatedTransport(_Echo())).commands["whirl"]
    assert spec.ranges()["speed_rpm"].startswith("above 0 to 6000")


def test_f13_check_driver_says_when_it_cancels() -> None:
    assert "cancelled 10 ms" in (check_driver.__doc__ or "")
    assert "halfway" not in (check_driver.__doc__ or "")


# ----------------------------------------------------------------------
# F16: every simulated device says which driver it stands in for, and its maturity


def test_f16_both_kinds_of_simulation_report_the_driver_they_stand_for() -> None:
    config = {
        "labmux": 1,
        "lab": {"name": "t"},
        "devices": {
            "balance": {"driver": "mettler.sics_balance"},  # simulated by its emulator
            "stirrer": {"driver": "namur.hotplate_stirrer"},  # simulated by a generic twin
            "scale": {"driver": "sim.balance"},  # a simulator, standing for itself
        },
    }
    lab = build_lab(config, simulate=True)
    emulated = lab.describe_device("balance")
    twin = lab.describe_device("stirrer")
    # The keys of today are kept: the twin's class is a simulator, the emulated driver is not.
    assert (emulated["maturity"], twin["maturity"]) == ("experimental", "simulated")
    assert emulated["stands_in_for"] == {
        "driver": "mettler.sics_balance",
        "maturity": "experimental",
        "by": "emulator",
    }
    assert twin["stands_in_for"] == {
        "driver": "namur.hotplate_stirrer",
        "maturity": "experimental",
        "by": "twin",
    }
    assert lab.describe_device("scale")["stands_in_for"] == {
        "driver": "sim.balance",
        "maturity": "simulated",
        "by": "driver",
    }
    # The same in the inventory the model reads, and it agrees with what approvals cite.
    briefs = {d["id"]: d for d in lab.describe()["devices"]}
    assert briefs["stirrer"]["stands_in_for"] == twin["stands_in_for"]
    assert driver_maturity(lab.device("stirrer")).value == twin["stands_in_for"]["maturity"]


def test_f16_a_real_device_has_no_stand_in() -> None:
    lab = make_lab()
    hs = lab.device("hs_1")
    assert not hs.simulated and hs.stands_in_for() is None
    assert "stands_in_for" not in lab.describe_device("hs_1")
    assert "stands_in_for" not in lab.describe()["devices"][0]


# ----------------------------------------------------------------------
# F14: the comment on AgentConfig.limits names the limits that exist


def test_f14_agent_limits_comment_names_the_real_limits() -> None:
    import dataclasses
    import inspect

    from labmux.agent import AgentLimits

    source = inspect.getsource(AgentConfig)
    for field in dataclasses.fields(AgentLimits):
        assert field.name in source, field.name
    assert "how many model calls" not in source and "how long..." not in source


# ----------------------------------------------------------------------
# F15: two answers in the same moment


def _broker() -> tuple[ApprovalBroker, list[tuple[str, dict[str, Any]]]]:
    records: list[tuple[str, dict[str, Any]]] = []
    broker = ApprovalBroker(
        EventBus(), timeout_s=5, record=lambda event, **fields: records.append((event, fields))
    )
    return broker, records


async def _outcome(asking: asyncio.Task[ApprovalDecision]) -> bool:
    try:
        decision = await asking
    except ApprovalDeniedError:
        return False
    return decision.approved


@pytest.mark.parametrize("console_first", [True, False])
@pytest.mark.parametrize(("console", "prompt"), [(True, False), (False, True)])
async def test_f15_console_and_own_prompt_in_the_same_moment_a_no_wins(
    console_first: bool, console: bool, prompt: bool
) -> None:
    broker, _ = _broker()
    release = asyncio.Event()

    async def own_prompt(request: ApprovalRequest) -> ApprovalDecision:
        await release.wait()
        return ApprovalDecision(prompt, "pat", "terminal")

    request = _request()
    asking = asyncio.create_task(broker.request(request, approver=own_prompt, trust="operator"))
    while not broker.pending():
        await asyncio.sleep(0)
    await asyncio.sleep(0)  # the prompt is waiting
    # Both in the same turn of the loop, before the broker looks.
    if console_first:
        broker.resolve(request.id, approved=console, approver="kim")
        release.set()
    else:
        release.set()
        broker.resolve(request.id, approved=console, approver="kim")
    assert await _outcome(asking) is False


@pytest.mark.parametrize("first", [True, False])
async def test_f15_two_resolves_in_the_same_moment_the_first_counts(first: bool) -> None:
    broker, records = _broker()
    request = _request()
    asking = asyncio.create_task(broker.request(request, approver=None, trust="operator"))
    broker.attach_channel("console")
    while not broker.pending():
        await asyncio.sleep(0)
    broker.resolve(request.id, approved=first, approver="kim")
    with pytest.raises(ApprovalAlreadyDecidedError) as late:
        broker.resolve(request.id, approved=not first, approver="lee")
    assert late.value.details["first"]["approved"] is first
    assert await _outcome(asking) is first
    assert [event for event, _ in records] == ["approval.late_answer"]


@pytest.mark.parametrize("first", [True, False])
async def test_f15_two_resolves_from_other_threads(first: bool) -> None:
    broker, records = _broker()
    broker.bind_loop(asyncio.get_running_loop())
    broker.attach_channel("console")
    request = _request()
    asking = asyncio.create_task(broker.request(request, approver=None, trust="operator"))
    while not broker.pending():
        await asyncio.sleep(0)

    def from_a_thread() -> tuple[concurrent.futures.Future[Any], concurrent.futures.Future[Any]]:
        one = broker.resolve_threadsafe(request.id, approved=first, approver="kim")
        two = broker.resolve_threadsafe(request.id, approved=not first, approver="lee")
        return one, two

    one, two = await asyncio.to_thread(from_a_thread)
    assert await _outcome(asking) is first
    assert one.result(timeout=1) is request
    with pytest.raises(ApprovalAlreadyDecidedError):
        two.result(timeout=1)
    assert [event for event, _ in records] == ["approval.late_answer"]


# ----------------------------------------------------------------------
# Found while verifying the follow-ups


async def test_f10_a_digest_seen_for_an_identical_earlier_request_is_refused_by_the_console() -> None:
    import httpx2

    from labmux.web import create_app

    token = "f10-operator-token-for-the-core-follow-up-tests"
    origin = "http://127.0.0.1:8765"
    page = {"origin": origin, "sec-fetch-site": "same-origin"}
    lab = make_lab()
    async with lab:
        app = create_app(lab, Toolset(lab), operator_token=token, allowed_hosts=["127.0.0.1:8765"])
        try:
            app.state.console.presence.enter()  # a console page is open
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url=origin, trust_env=False) as http:
                signed = await http.post(
                    "/api/session", json={"token": token, "operator": "pat"}, headers=page
                )
                assert signed.status_code == 200, signed.text
                cookie = {"cookie": f"labmux_session={signed.cookies['labmux_session']}"}
                http.cookies.clear()
                ctx = CallContext(actor="model:test", source="mcp", session_id="m")
                seen: list[str] = []
                for _ in range(2):  # the same request twice: the first is answered, then sent again
                    job = await lab.submit("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=ctx)
                    async with asyncio.timeout(2):
                        while not lab.approvals.pending():
                            await asyncio.sleep(0.005)
                    (request,) = lab.approvals.pending()
                    url = f"/api/approvals/{request.id}"
                    for old in seen:  # what the requester could have been told before
                        replayed = await http.post(
                            url, json={"approved": True, "digest": old}, headers={**page, **cookie}
                        )
                        assert replayed.status_code == 409, replayed.text
                        assert replayed.json()["error"]["type"] == "digest_mismatch"
                        assert job.state is JobState.PENDING_APPROVAL
                    answered = await http.post(
                        url, json={"approved": True, "digest": request.digest}, headers={**page, **cookie}
                    )
                    assert answered.status_code == 200, answered.text
                    await job.wait(2)
                    assert job.state is JobState.SUCCEEDED
                    seen.append(request.digest)
                assert seen[0] != seen[1]
        finally:
            await app.state.console.aclose()


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
async def test_f6_a_state_directory_of_an_older_run_still_starts_and_the_latch_file_is_private(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "lab.lock").write_text("")
    (state / "estop.json").write_text(json.dumps({"engaged": False}))
    (state / "estop.json.tmp").write_text("left behind by a crash")  # a temporary file of an older run
    for path in (state / "lab.lock", state / "estop.json", state / "estop.json.tmp"):
        path.chmod(0o644)
    state.chmod(0o755)
    lab = make_lab(state_dir=state)
    async with lab:
        assert not any("can be written by others" in w for w in lab.warnings)
        await lab.emergency_stop("test")
        assert lab.estop.engaged
    assert stat.S_IMODE((state / "estop.json").stat().st_mode) == 0o600
    assert json.loads((state / "estop.json").read_text())["engaged"] is True
    assert not (state / "estop.json.tmp").exists()
    assert stat.S_IMODE(state.stat().st_mode) == 0o755  # the operator's directory is left as it is


async def test_f4_names_a_caller_made_up_are_bounded_too() -> None:
    lab = make_lab()
    async with lab:
        tools = Toolset(lab)
        ctx = CallContext(actor="m", session_id="s")
        long = "y" * 50_000
        for args in (
            {"device_id": "hs_1", "command": "start_mixing", "params": {long: 1, "speed_rpm": 300}},
            {"device_id": long, "command": "start_mixing"},
            {"device_id": "hs_1", "command": long},
        ):
            result = await tools.call("execute_command", args, ctx)
            assert result.is_error
            assert len(json.dumps(result.data)) < 5000, args.keys()
            assert "(50000 characters)" in result.data["error"]["message"]
            record = lab.audit.last("command.rejected")
            assert record is not None and len(json.dumps(record)) < 5000
        with pytest.raises(LabmuxError) as unknown:
            lab.device("hs_1").property_spec(long)
        assert len(unknown.value.message) < 300
        validator = SchemaValidator(
            {"type": "object", "properties": {"a": {"type": "number"}}, "additionalProperties": False},
            where="d.c",
        )
        (violation,) = validator.violations({long: 1})
        assert len(violation["param"]) < 300 and len(violation["message"]) < 300


# ----------------------------------------------------------------------
# G1/G2 (second wave), checked again: a lab that starts with the emergency stop engaged


def _latched_lab(state: Path, device: Device) -> Lab:
    """A lab with a state directory whose latch was engaged by an earlier run."""
    lab = Lab(
        "g1v",
        policy=SafetyPolicy(confirm_at=None, stop_timeout_s=0.3),
        state_dir=state,
        audit=AuditLog(state / "audit.jsonl"),
    )
    lab.add_device(device)
    return lab


class _SlowToConnect(ToyScale):
    """A scale whose connect sequence takes a while and may fail."""

    driver = "test.slow_to_connect"

    def setup(self) -> None:
        super().setup()
        self.connect_delay_s = 0.0
        self.connect_failure: Exception | None = None

    async def on_connect(self) -> None:
        await asyncio.sleep(self.connect_delay_s)
        if self.connect_failure is not None:
            raise self.connect_failure


async def _engage_and_restart(state: Path) -> Lab:
    first = _latched_lab(state, _SlowToConnect("scale_1"))
    async with first:
        await first.emergency_stop("spill")
    return _latched_lab(state, _SlowToConnect("scale_1"))


def _slow(lab: Lab) -> _SlowToConnect:
    device = lab.device("scale_1")
    assert isinstance(device, _SlowToConnect)
    return device


async def test_g1_stops_of_a_device_left_out_say_why_and_still_raise_the_alarm(tmp_path: Path) -> None:
    from labmux.agent.backend import ToolCall
    from labmux.agent.loop import _stop_alert

    lab = await _engage_and_restart(tmp_path)
    async with lab:
        tools = Toolset(lab)
        stop = await tools.call("stop_device", {"device_id": "scale_1"})
        assert not stop.is_error and stop.data["outcome"] == "not_connected"
        assert "the emergency stop is engaged" in stop.data["error"]
        assert "scale_1 DID NOT CONFIRM A SAFE STATE" in stop.data["warning"]  # labmux sent it nothing
        again = await tools.call("emergency_stop", {"reason": "again"})
        assert again.data["devices"]["scale_1"]["outcome"] == "not_connected"
        assert "the emergency stop is engaged" in again.data["devices"]["scale_1"]["error"]
        assert "NOT ALL DEVICES CONFIRMED A SAFE STATE: scale_1" in again.data["warning"]
        # The agent's own alert (G2: the failure phrases are unchanged) fires on both.
        assert "DID NOT CONFIRM A SAFE STATE" in _stop_alert(ToolCall("1", "stop_device", {}), stop.data)
        assert "NOT ALL DEVICES" in _stop_alert(ToolCall("2", "emergency_stop", {}), again.data)
        # A wait for one of its properties says why, as a read does - not "reconnect it".
        waited = await tools.call(
            "wait",
            {"seconds": 1, "until": {"device_id": "scale_1", "property": "mass_g", "op": ">", "value": -1}},
        )
        assert waited.is_error and "the emergency stop is engaged" in waited.data["error"]["message"]
        job = await lab.run_protocol(
            [
                {
                    "wait_until": {
                        "device": "scale_1",
                        "property": "mass_g",
                        "op": ">",
                        "value": -1,
                        "timeout_s": 1,
                    }
                }
            ]
        )
        assert isinstance(job, Job)
        await job.wait(2)
        assert job.error is not None and "the emergency stop is engaged" in job.error["message"]
        assert _slow(lab).state is DeviceState.DISCONNECTED


async def test_g2_the_agent_alert_fires_on_a_stop_that_was_not_accepted_and_not_on_one_that_was() -> None:
    from labmux.agent.backend import ToolCall
    from labmux.agent.loop import _stop_alert

    # Long enough for every device to accept the stop on a busy computer too; the balance that
    # never answers is waited for that long.
    lab = make_lab(SafetyPolicy(stop_timeout_s=1.0))
    async with lab:
        accepted = await lab.emergency_stop("test")
        assert "Every device accepted the stop" in accepted["message"]
        assert "may still be coming to rest" in accepted["message"]
        assert _stop_alert(ToolCall("1", "emergency_stop", {}), accepted) == ""
        await lab.reset_emergency_stop(operator="pat")
        lab.device("scale_1").unreachable = True  # type: ignore[attr-defined]
        refused = await lab.emergency_stop("test")
        assert "NOT ALL DEVICES CONFIRMED A SAFE STATE" in _stop_alert(
            ToolCall("2", "emergency_stop", {}), refused
        )


async def test_g1_the_warning_of_a_failed_connect_after_the_reset_ends_with_its_reconnection(
    tmp_path: Path,
) -> None:
    lab = await _engage_and_restart(tmp_path)
    async with lab:
        _slow(lab).connect_failure = OSError("no answer")
        outcome = await lab.reset_emergency_stop(operator="pat", note="checked")
        assert not lab.estop.engaged and outcome["scale_1"] is not None
        assert any("scale_1 could not be connected" in w for w in lab.status()["warnings"])
        _slow(lab).connect_failure = None
        await lab.connect_device("scale_1", operator="pat")
        assert _slow(lab).state is DeviceState.IDLE
        # It is connected now: the warning would tell a model or an operator otherwise.
        assert not any("scale_1 could not be connected" in w for w in lab.status()["warnings"])


async def test_g1_a_lab_closed_while_the_reset_connects_leaves_no_device_connected(tmp_path: Path) -> None:
    lab = await _engage_and_restart(tmp_path)
    await lab.start()
    _slow(lab).connect_delay_s = 0.3
    reset = asyncio.create_task(lab.reset_emergency_stop(operator="pat", note="checked"))
    await asyncio.sleep(0.05)
    await lab.close()
    assert await reset == {"scale_1": None}  # the reset and its connection were seen through ...
    assert _slow(lab).state is DeviceState.DISCONNECTED  # ... and the device disconnected after it
    assert not lab.estop.engaged
