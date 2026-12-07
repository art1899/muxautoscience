"""Regression tests for the core follow-ups G1-G7 (found when SAFETY.md was fact-checked against the code).

Each test names the follow-up it covers.  They test through the public API: ``Lab``, ``Device``,
``labmux.config``, ``labmux.audit`` and the safety modules.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from conftest import make_lab
from labmux import Device, DeviceState, JobState, Lab, SafetyPolicy
from labmux.audit import AuditLog
from labmux.capability import capability_spec
from labmux.config import build_lab
from labmux.errors import ConfigurationError, DeviceNotConnectedError, EmergencyStopActiveError
from labmux.safety.lock import private_dir
from labmux.tools import Toolset
from toys import Thermal, ToyHeaterShaker

pytestmark = pytest.mark.anyio


def events(state: Path) -> list[str]:
    """The events of the audit log in ``state``, in order."""
    return [json.loads(line)["event"] for line in (state / "audit.jsonl").read_text().splitlines()]


# ----------------------------------------------------------------------
# G1: a lab whose emergency stop is engaged does not initialise instruments


class Homing(ToyHeaterShaker):
    """A heater-shaker whose connect sequence acts (like a robot that homes its axes)."""

    driver = "test.homing"

    def setup(self) -> None:
        super().setup()
        self.connects = 0
        self.disconnects = 0
        self.connect_failure: Exception | None = None
        self.connect_delay_s = 0.0

    async def on_connect(self) -> None:
        self.connects += 1
        if self.connect_delay_s:
            await asyncio.sleep(self.connect_delay_s)
        if self.connect_failure is not None:
            raise self.connect_failure

    async def on_disconnect(self) -> None:
        self.disconnects += 1


def homing_lab(state: Path, **kwargs: Any) -> Lab:
    lab = Lab(
        "g1",
        policy=SafetyPolicy(confirm_at=None, stop_timeout_s=0.5),
        state_dir=state,
        audit=AuditLog(state / "audit.jsonl"),
    )
    lab.add_device(Homing("hs_1"))
    lab.add_device(Homing("hs_2"), **kwargs)
    return lab


async def stopped_before_restart(state: Path) -> None:
    first = homing_lab(state)
    async with first:
        await first.emergency_stop("smoke from the shaker")


def homing(lab: Lab, device_id: str) -> Homing:
    device = lab.device(device_id)
    assert isinstance(device, Homing)
    return device


async def test_g1_a_lab_that_starts_latched_connects_no_device(tmp_path: Path) -> None:
    await stopped_before_restart(tmp_path)
    lab = homing_lab(tmp_path)
    async with lab:
        assert lab.estop.engaged
        # Before the fix: on_connect of every device ran, in a lab that "stays stopped".
        assert [homing(lab, d).connects for d in ("hs_1", "hs_2")] == [0, 0]
        assert all(d.state is DeviceState.DISCONNECTED for d in lab.devices.values())
        # start() says, per device, why it is not connected.
        outcome = await lab.start()
        for device_id in ("hs_1", "hs_2"):
            error = outcome[device_id]
            assert error is not None and error["code"] == "device_not_connected"
            assert "not connected: the emergency stop is engaged" in error["message"]
        # So do the lab's status and its inventory.
        status = lab.status()["devices"]["hs_1"]
        assert status["state"] == "disconnected"
        assert status["connection"] == "not connected: the emergency stop is engaged"
        brief = next(d for d in lab.describe()["devices"] if d["id"] == "hs_1")
        assert brief["connection"] == "not connected: the emergency stop is engaged"
        assert lab.describe_device("hs_1")["connection"] == "not connected: the emergency stop is engaged"
        # A command that acts meets the latch first; reads and stop commands answer as for any
        # device that is not connected - with the reason.
        with pytest.raises(EmergencyStopActiveError):
            await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        with pytest.raises(DeviceNotConnectedError, match="the emergency stop is engaged"):
            await lab.read("hs_1")
        with pytest.raises(DeviceNotConnectedError, match="the emergency stop is engaged"):
            await lab.execute("hs_1", "stop_mixing")
        assert (await lab.stop_device("hs_1"))["outcome"] == "not_connected"
        assert homing(lab, "hs_1").connects == 0
    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    started = [r for r in records if r["event"] == "lab.started"][-1]
    assert started["devices"]["hs_1"]["state"] == "disconnected"


async def test_g1_reset_connects_the_devices_that_start_left_out(tmp_path: Path) -> None:
    await stopped_before_restart(tmp_path)
    lab = homing_lab(tmp_path)
    seen: list[dict[str, Any]] = []
    async with lab:
        lab.events.add_listener(lambda event: seen.append({"event": event.type, **event.data}))
        result = await lab.reset_emergency_stop(operator="pat", note="checked the shaker")
        assert result == {"hs_1": None, "hs_2": None}
        assert not lab.estop.engaged
        assert [homing(lab, d).connects for d in ("hs_1", "hs_2")] == [1, 1]
        assert all(d.state is DeviceState.IDLE for d in lab.devices.values())
        assert "connection" not in lab.status()["devices"]["hs_1"]
        assert "temperature_c" in await lab.read("hs_1")
        job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        assert job.state is JobState.SUCCEEDED
        # A second reset has nothing to connect.
        assert await lab.reset_emergency_stop(operator="pat") == {}
        assert homing(lab, "hs_1").connects == 1
    names = events(tmp_path)
    assert names.index("estop.reset") < names.index("devices.connected") < names.index("command.succeeded")
    assert any(e["event"] == "device.state" and e["device_id"] == "hs_1" for e in seen)


async def test_g1_connect_device_is_refused_while_the_latch_is_engaged(tmp_path: Path) -> None:
    await stopped_before_restart(tmp_path)
    lab = homing_lab(tmp_path)
    async with lab:
        with pytest.raises(EmergencyStopActiveError, match="hs_1"):
            await lab.connect_device("hs_1", operator="pat")
        assert homing(lab, "hs_1").connects == 0
        assert lab.device("hs_1").state is DeviceState.DISCONNECTED
    # Also a device that is connected: it is not disconnected and initialised again under the latch.
    lab = homing_lab(tmp_path)
    async with lab:
        await lab.reset_emergency_stop(operator="pat", note="checked")
        await lab.emergency_stop("again")
        with pytest.raises(EmergencyStopActiveError):
            await lab.connect_device("hs_2", operator="pat")
        assert (homing(lab, "hs_2").connects, homing(lab, "hs_2").disconnects) == (1, 0)
        await lab.reset_emergency_stop(operator="pat", note="checked again")
        await lab.connect_device("hs_2", operator="pat")  # afterwards it is
        assert homing(lab, "hs_2").connects == 2
    assert "device.reconnect" in events(tmp_path)


async def test_g1_a_device_that_fails_to_connect_on_reset_goes_to_error_and_the_reset_succeeds(
    tmp_path: Path,
) -> None:
    await stopped_before_restart(tmp_path)
    lab = homing_lab(tmp_path, connect_timeout_s=0.2)
    async with lab:
        homing(lab, "hs_1").connect_failure = OSError("no answer on the port")
        homing(lab, "hs_2").connect_delay_s = 5.0  # longer than its connect time-out
        result = await lab.reset_emergency_stop(operator="pat", note="checked the shaker")
        assert not lab.estop.engaged  # the reset went through
        assert set(result) == {"hs_1", "hs_2"}
        assert result["hs_1"] is not None and "no answer on the port" in result["hs_1"]["message"]
        assert result["hs_2"] is not None and "did not connect within 0.2 s" in result["hs_2"]["message"]
        assert lab.device("hs_1").state is DeviceState.ERROR
        assert lab.device("hs_2").state is DeviceState.ERROR
        for device_id in ("hs_1", "hs_2"):
            assert any(device_id in w and "could not be connected" in w for w in lab.warnings)
            assert lab.status()["devices"][device_id]["error"] == result[device_id]
        assert any("could not be connected" in w for w in lab.status()["warnings"])
        # An operator fixes it and reconnects it, as after any failed start.
        homing(lab, "hs_1").connect_failure = None
        await lab.connect_device("hs_1", operator="pat")
        assert lab.device("hs_1").state is DeviceState.IDLE


async def test_g1_a_lab_stopped_before_it_was_started_comes_up_without_connecting() -> None:
    # No state directory: the latch lives in memory, but holds from the moment it is set.
    lab = make_lab()
    await lab.emergency_stop("stopped before the start")
    async with lab:
        assert lab.device("hs_1").state is DeviceState.DISCONNECTED
        assert lab.status()["devices"]["scale_1"]["connection"].startswith("not connected")
        await lab.reset_emergency_stop(operator="pat")
        assert lab.device("hs_1").state is DeviceState.IDLE


# ----------------------------------------------------------------------
# G2: a stop that every device accepted is not "everything is at rest"

ACCEPTED = "accepted the stop"
COMING_TO_REST = "may still be coming to rest"
LOOK_FIRST = "before anyone reaches in"


async def test_g2_the_emergency_stop_does_not_claim_that_a_braking_rotor_is_at_rest(tmp_path: Path) -> None:
    config = {
        "labmux": 1,
        "safety": {"confirm_at": "never"},
        "simulation": {"time_scale": 10},
        "devices": {"centrifuge": {"driver": "sim.centrifuge"}},
    }
    lab = build_lab(config, base_dir=tmp_path)
    async with lab:
        await (await lab.submit("centrifuge", "close_door")).wait(5)
        await lab.submit("centrifuge", "spin", {"rcf_xg": 3000, "duration_s": 600})
        # Up to 3000 rpm: braking then takes about a second of real time at this time scale, long
        # against how late a busy computer reads the rotor after the stop.
        async with asyncio.timeout(30):
            while (await lab.read("centrifuge", ["rotor_speed_rpm"]))["rotor_speed_rpm"]["value"] < 3000:
                await asyncio.sleep(0.01)
        summary = await lab.emergency_stop("test")
        assert summary["devices"] == {"centrifuge": {"outcome": "stopped"}}  # the key stays
        rotor = await lab.read("centrifuge", ["rotor_at_rest"])
        assert rotor["rotor_at_rest"]["value"] is False  # still braking ...
        message = summary["message"]
        # ... which the summary must not deny.  Before the fix: "All devices confirmed their safe state."
        assert "confirmed their safe state" not in message
        assert f"Every device {ACCEPTED}" in message
        assert COMING_TO_REST in message and LOOK_FIRST in message
        assert "stays stopped until a human operator resets it" in message


async def test_g2_stop_device_explains_stopped_and_the_failure_phrases_stay() -> None:
    # Long enough for the shaker to accept the stop on a busy computer too; the balance that never
    # answers is waited for that long.
    lab = make_lab(SafetyPolicy(stop_timeout_s=1.0))
    async with lab:
        summary = await lab.stop_device("hs_1", "test")
        assert summary["outcome"] == "stopped" and "warning" not in summary
        # What "stopped" means is said where the model reads about the tool.
        description = next(t for t in Toolset(lab).specs() if t.name == "stop_device").description
        assert ACCEPTED in description and COMING_TO_REST in description and LOOK_FIRST in description
        # A device that does not answer: the failure phrases the front ends match are unchanged.
        lab.device("scale_1").unreachable = True  # type: ignore[attr-defined]
        failed = await lab.stop_device("scale_1", "test")
        assert "scale_1 DID NOT CONFIRM A SAFE STATE" in failed["warning"] and "message" not in failed
        everything = await lab.emergency_stop("test")
        assert "NOT ALL DEVICES CONFIRMED A SAFE STATE: scale_1" in everything["warning"]
        assert "message" not in everything


# ----------------------------------------------------------------------
# G3: what connecting does to an instrument is visible before anyone connects

HOMES = "initialises the robot: homes all axes and discards tips found on the channels"


class Initialising(ToyHeaterShaker):
    driver = "test.initialising"
    connect_effects = HOMES


def test_g3_connect_effects_are_published_in_the_descriptor_and_describe_device() -> None:
    device = Initialising("hs_9")
    assert device.descriptor().to_dict()["connect_effects"] == HOMES
    lab = make_lab()
    lab.add_device(device)
    assert lab.describe_device("hs_9")["connect_effects"] == HOMES  # before anything is connected
    # A driver that declares nothing publishes nothing.
    assert Device.connect_effects == ""
    assert "connect_effects" not in lab.device("hs_1").descriptor().to_dict()
    assert "connect_effects" not in lab.describe_device("hs_1")


@pytest.mark.parametrize(
    "value",
    [
        5,
        None,
        "   ",
        "homes the axes\nand then writes the settings",
        "homes the axes ‮esrever",
        "x" * 301,
    ],
    ids=["not a str", "None", "blank", "line break", "bidi override", "too long"],
)
def test_g3_connect_effects_are_checked_where_the_driver_class_is_written(value: object) -> None:
    with pytest.raises(ConfigurationError, match="connect_effects") as caught:
        type("Bad", (ToyHeaterShaker,), {"driver": "test.bad", "connect_effects": value})
    assert caught.value.hint and "connect_effects = " in caught.value.hint


def test_g3_three_hundred_printable_characters_are_allowed() -> None:
    cls = type("Fine", (ToyHeaterShaker,), {"driver": "test.fine", "connect_effects": "y" * 299 + "°"})
    assert cls("hs_8").descriptor().to_dict()["connect_effects"].endswith("°")


# ----------------------------------------------------------------------
# G4: an anchor that cannot be written is one line in the log and a warning of the lab


def blocked_anchor(tmp_path: Path) -> Path:
    """An anchor path whose directory cannot be created: a file stands where it would go."""
    (tmp_path / "blocker").write_text("not a directory")
    return tmp_path / "blocker" / "anchors" / "lab.anchors.jsonl"


def test_g4_a_failed_anchor_is_one_line_without_a_traceback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    anchors = blocked_anchor(tmp_path)
    audit = AuditLog(tmp_path / "audit.jsonl", anchor_path=anchors, anchor_every=2)
    with caplog.at_level(logging.DEBUG, logger="labmux.audit"):
        audit.record("one")
        audit.record("two")  # the anchor is due here, and fails - the record stands
    assert audit.head["seq"] == 2
    errors = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(errors) == 1  # before the fix: log.exception, with the whole traceback
    assert errors[0].exc_info is None
    assert errors[0].getMessage().startswith(f"audit anchors cannot be written to {anchors}: ")
    assert "NotADirectoryError" in errors[0].getMessage()
    assert any(r.levelno == logging.DEBUG and r.exc_info for r in caplog.records)  # for --debug
    assert audit.anchor_problem == errors[0].getMessage()
    audit.close()  # the anchor on closing fails the same way, and closing goes through


async def test_g4_a_failed_anchor_is_a_warning_of_the_lab_and_never_stops_it(tmp_path: Path) -> None:
    anchors = blocked_anchor(tmp_path)
    audit = AuditLog(tmp_path / "audit.jsonl", anchor_path=anchors, anchor_every=1)
    lab = make_lab(SafetyPolicy(confirm_at=None), audit=audit)
    async with lab:
        job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 30})
        assert job.state is JobState.SUCCEEDED  # an anchor that cannot be written stops nothing
        warnings = [w for w in lab.status()["warnings"] if w.startswith("audit anchors cannot be written")]
        assert len(warnings) == 1 and str(anchors) in warnings[0]
        assert (await lab.emergency_stop("test"))["devices"]["hs_1"]["outcome"] == "stopped"
    assert audit.head["seq"] > 3 and (tmp_path / "audit.jsonl").exists()


# ----------------------------------------------------------------------
# G5: every directory private_dir creates is 0700, whatever the umask


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_g5_private_dir_creates_missing_parents_private(tmp_path: Path, umask: int) -> None:
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    existing.chmod(0o755)
    target = existing / "a" / "b" / "state"
    old = os.umask(umask)
    try:
        assert private_dir(target) == target
    finally:
        os.umask(old)
    for created in (existing / "a", existing / "a" / "b", target):
        # Before the fix the parents got the umask's mode: 0777 with umask 0, 0755 with 022.
        assert stat.S_IMODE(created.stat().st_mode) == 0o700, created
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755  # what exists is left as it is
    private_dir(target)  # again: nothing to create, nothing changed
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


def test_g5_private_dir_fails_as_mkdir_does(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    with pytest.raises(FileExistsError):
        private_dir(tmp_path / "file")
    with pytest.raises(NotADirectoryError):
        private_dir(tmp_path / "file" / "below")
    link = tmp_path / "link"
    # Windows has links to files and links to directories, and fixes which one a link is when it is made;
    # a dangling link is made as one to a file unless asked otherwise, and Windows will not open a directory
    # through a link to a file. POSIX ignores target_is_directory.
    link.symlink_to(tmp_path / "existing_target", target_is_directory=True)  # dangling
    with pytest.raises(FileExistsError):
        private_dir(link)
    (tmp_path / "existing_target").mkdir()
    assert private_dir(link) == link  # a link to a directory is that directory


def test_g5_a_parent_that_is_a_file_is_named_as_such_where_mkdir_says_path_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows' mkdir below a file says "the system cannot find the path specified".
    (tmp_path / "file").write_text("x")
    real_mkdir = os.mkdir

    def windows_mkdir(path: Any, mode: int = 0o777) -> None:
        if not os.path.isdir(os.path.dirname(path)):
            raise FileNotFoundError(2, "The system cannot find the path specified", str(path))
        real_mkdir(path, mode)

    monkeypatch.setattr(os, "mkdir", windows_mkdir)
    with pytest.raises(NotADirectoryError) as raised:
        private_dir(tmp_path / "file" / "below")
    assert raised.value.filename == str(tmp_path / "file" / "below")


# ----------------------------------------------------------------------
# G7: a device does not publish escalations that its narrowed range cannot reach


class Lukewarm(ToyHeaterShaker):
    driver = "test.lukewarm"
    limits = {"set_target_temperature": {"temperature_c": {"max": 70}}}


def published_escalations(data: dict[str, Any], command: str) -> list[dict[str, Any]]:
    return list(data["commands"][command].get("escalations", []))


def test_g7_a_class_limit_below_the_threshold_leaves_the_escalation_out() -> None:
    device = Lukewarm("hs_7")
    # Before the fix: "risk rises to high above 90 degC" on a heater that cannot get there.
    assert published_escalations(device.descriptor().to_dict(), "set_target_temperature") == []
    assert device.command_spec("set_target_temperature").escalations  # still part of the spec ...
    # ... and of the capability's own specification, which knows nothing of this heater.
    standard = capability_spec(Thermal).to_dict()["commands"]["set_target_temperature"]
    assert [e["above"] for e in standard["escalations"]] == [90]
    # A heater that can get there publishes it.
    full = ToyHeaterShaker("hs_6").descriptor().to_dict()
    assert [e["above"] for e in published_escalations(full, "set_target_temperature")] == [90]


@pytest.mark.parametrize(("site_max", "kept"), [(80, False), (90, False), (95, True)])
def test_g7_a_site_limit_below_the_threshold_leaves_the_escalation_out(site_max: float, kept: bool) -> None:
    lab = make_lab()
    lab.add_device(
        ToyHeaterShaker("hs_2"), limits={"set_target_temperature": {"temperature_c": {"max": site_max}}}
    )
    escalations = published_escalations(lab.describe_device("hs_2"), "set_target_temperature")
    assert bool(escalations) is kept  # above 90 cannot be asked for with a maximum of 90
    assert published_escalations(lab.describe_device("hs_1"), "set_target_temperature")  # unlimited
