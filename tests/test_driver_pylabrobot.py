"""Tests of the PyLabRobot bridge (``labmux.drivers.pylabrobot_bridge``).

Everything runs against PyLabRobot's own deck, resources and trackers, with
the bridge's recording back end (``simulated=True``) or PyLabRobot's
chatterbox back end, whose printing pytest captures.  No robot is involved.

Where a test needs what only a real back end does - a time-out while the
robot carries on, a port that is opened before the firmware answers, tips
that are refused - it uses a stand-in that says which part of the
PyLabRobot 0.2.2 sources it was written from.  Such a test shows that the
bridge does what it promises in that situation, not that a robot gets there.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml

pytest.importorskip("pylabrobot")

from pylabrobot.liquid_handling.backends.backend import LiquidHandlerBackend

from conftest import Approver
from labmux import CallContext, Lab, SafetyPolicy
from labmux.config import build_lab, load_config
from labmux.drivers.pylabrobot_bridge import DEVICE_NOTES, PlrLiquidHandler, recording_backend
from labmux.errors import (
    CommandStoppedError,
    CommunicationError,
    ConfigurationError,
    DeviceBusyError,
    DeviceError,
    IdentityMismatchError,
    InterlockError,
    InvalidParametersError,
    OutcomeUnknownError,
)
from labmux.jobs import JobState
from labmux.model import DeviceState
from labmux.registry import registry
from labmux.testing import check_driver

pytestmark = pytest.mark.anyio

TIPS = "hamilton_96_tiprack_300uL_filter"
PLATE = "cor_96_wellplate_360uL_Fb"
RAIL = {
    "backend": "hamilton_star",
    "deck": "hamilton_starlet",
    "carriers": [
        {"name": "tips", "type": "TIP_CAR_480_A00", "rails": 3},
        {"name": "plates", "type": "PLT_CAR_L5AC_A00", "rails": 15},
    ],
    "labware_types": [TIPS, PLATE],
    "time_scale": 100_000.0,
}
# A built-in back end is accepted only with its own robot's deck, so the slot-based deck comes with
# PyLabRobot's OT-2 back end; in simulation the recording back end takes its place.
SLOTTED = {
    "backend": "pylabrobot.liquid_handling.backends.opentrons_backend:OpentronsOT2Backend",
    "deck": "opentrons_ot2",
    "labware_types": [TIPS, PLATE],
    "time_scale": 100_000.0,
}
CHATTERBOX = "pylabrobot.liquid_handling.backends.chatterbox:LiquidHandlerChatterboxBackend"


def make(options: dict[str, Any] | None = None, **changes: Any) -> PlrLiquidHandler:
    return PlrLiquidHandler("lh_1", options={**(options or RAIL), **changes}, simulated=True)


async def ready(options: dict[str, Any] | None = None, **changes: Any) -> PlrLiquidHandler:
    """A connected simulated robot with a tip rack and two plates; A1:B1 of the source hold 200 uL."""
    device = make(options, **changes)
    await device.connect()
    tips, source, dest = (
        ("tips/1", "plates/1", "plates/2") if device.options.deck != "opentrons_ot2" else "123"
    )  # type: ignore[attr-defined]
    await device.invoke("load_labware", {"slot": tips, "labware_type": TIPS})
    await device.invoke("load_labware", {"slot": source, "labware_type": PLATE, "labware_id": "SRC-1"})
    await device.invoke("load_labware", {"slot": dest, "labware_type": PLATE})
    await device.invoke("declare_volume", {"slot": source, "wells": ["A1", "B1"], "volume_ul": 200.0})
    return device


def calls(device: PlrLiquidHandler) -> list[str]:
    return [name for name, _ in device.plr.backend.calls if name != "setup"]


async def volumes(device: PlrLiquidHandler, slot: str, wells: list[str]) -> list[float]:
    rows = await device.invoke("read_volumes", {"slot": slot, "wells": wells})
    return [row["volume_ul"] for row in rows]


async def until(condition: Any, limit_s: float = 10.0) -> None:
    deadline = time.monotonic() + limit_s
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.002)


@pytest.fixture
async def robot() -> AsyncIterator[PlrLiquidHandler]:
    device = await ready()
    yield device
    await device.disconnect()


# ---------------------------------------------------------------------------
# transfers


@pytest.mark.parametrize("options", [RAIL, SLOTTED], ids=["rail_deck", "slot_deck"])
async def test_a_full_transfer(options: dict[str, Any]) -> None:
    device = await ready(options)
    source, dest = ("plates/1", "plates/2") if options is RAIL else ("2", "3")
    result = await device.invoke(
        "transfer",
        {
            "source_slot": source,
            "source_wells": ["A1", "B1"],
            "dest_slot": dest,
            "dest_wells": ["C1", "D1"],
            "volume_ul": 50.0,
            "mix_after_count": 1,
        },
    )
    assert result == {"transfer_count": 2, "tips_used_count": 2}
    assert calls(device) == ["pick_up_tips", "aspirate", "dispense", "aspirate", "dispense", "drop_tips"] * 2
    # One channel, whatever the head has; tips taken in rack order A1, B1.
    assert {tuple(c["channels"]) for _, c in device.plr.backend.calls if c} == {(0,)}
    assert [c["resources"] for n, c in device.plr.backend.calls if n == "pick_up_tips"] == [
        ["labmux_0_tipspot_A1"],
        ["labmux_0_tipspot_B1"],
    ]
    assert await volumes(device, source, ["A1", "B1"]) == [150.0, 150.0]
    assert await volumes(device, dest, ["C1", "D1"]) == [50.0, 50.0]
    assert await device.read("tips_attached") is False
    assert await device.read("pipette_channel_count") == 1
    await device.disconnect()


async def test_rail_deck_slots_are_carrier_sites_and_slot_deck_slots_are_numbers() -> None:
    assert make().commands["load_labware"].params["properties"]["slot"]["enum"][:2] == ["tips/1", "tips/2"]
    slotted = make(SLOTTED).commands["load_labware"].params["properties"]["slot"]["enum"]
    assert slotted == [str(n) for n in range(1, 12)]  # slot 12 holds the trash


async def test_new_tip_once_and_never(robot: PlrLiquidHandler) -> None:
    base = {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2", "volume_ul": 10.0}
    result = await robot.invoke("transfer", {**base, "dest_wells": ["A1", "A2", "A3"], "new_tip": "once"})
    assert result == {"transfer_count": 3, "tips_used_count": 1}
    with pytest.raises(InterlockError, match="needs a tip"):
        await robot.invoke("transfer", {**base, "dest_wells": ["A4"], "new_tip": "never"})
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    result = await robot.invoke("transfer", {**base, "dest_wells": ["A4"], "new_tip": "never"})
    assert result == {"transfer_count": 1, "tips_used_count": 0}
    assert await robot.read("tips_attached") is True


async def test_single_strokes_with_several_wells_are_several_strokes(robot: PlrLiquidHandler) -> None:
    await robot.invoke("pick_up_tips", {"slot": "tips/1", "wells": ["H12"]})
    await robot.invoke(
        "aspirate", {"slot": "plates/1", "wells": ["A1", "B1"], "volume_ul": 100.0, "flow_rate_ul_s": 50.0}
    )
    with pytest.raises(InterlockError, match="still holds liquid"):
        await robot.invoke("drop_tips", {"slot": "tips/1"})
    await robot.invoke("dispense", {"slot": "plates/2", "wells": ["A1", "A2", "A3", "A4"], "volume_ul": 50.0})
    assert calls(robot) == ["pick_up_tips"] + ["aspirate"] * 2 + ["dispense"] * 4
    assert [c["flow_rates"] for n, c in robot.plr.backend.calls if n == "aspirate"] == [[50.0], [50.0]]
    await robot.invoke("drop_tips", {"slot": "tips/1"})  # back where it came from
    await robot.invoke("pick_up_tips", {"slot": "tips/1", "wells": ["H12"]})
    await robot.invoke("drop_tips", {})  # into the trash
    with pytest.raises(InvalidParametersError, match="no tip at H12"):
        await robot.invoke("pick_up_tips", {"slot": "tips/1", "wells": ["H12"]})
    with pytest.raises(InvalidParametersError, match="one channel"):
        await robot.invoke("pick_up_tips", {"slot": "tips/1", "wells": ["A1", "B1"]})
    assert calls(robot)[-3:] == ["drop_tips", "pick_up_tips", "drop_tips"]


async def test_blow_out_and_tip_height_are_not_offered(robot: PlrLiquidHandler) -> None:
    for name in ("aspirate", "dispense"):
        assert "height_from_bottom_mm" not in robot.commands[name].params["properties"]
    assert "blow_out" not in robot.commands["dispense"].params["properties"]
    assert robot.commands["aspirate"].params["properties"]["volume_ul"]["maximum"] == 300  # the tips' volume


# ---------------------------------------------------------------------------
# refused before anything reaches the back end


async def test_tip_exhaustion(robot: PlrLiquidHandler) -> None:
    every = [f"{r}{c}" for c in range(1, 13) for r in "ABCDEFGH"]
    await robot.invoke("declare_volume", {"slot": "plates/1", "wells": ["C1"], "volume_ul": 300.0})
    request = {"source_slot": "plates/1", "source_wells": ["C1"], "dest_slot": "plates/2", "volume_ul": 1.0}
    result = await robot.invoke("transfer", {**request, "dest_wells": every})
    assert result == {"transfer_count": 96, "tips_used_count": 96}
    before = len(calls(robot))
    with pytest.raises(InvalidParametersError, match="1 unused tip.* have 0"):
        await robot.invoke("transfer", {**request, "dest_wells": ["A1"]})
    with pytest.raises(InvalidParametersError, match="have 0"):
        await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    assert len(calls(robot)) == before


async def test_aspirating_more_than_a_well_holds_is_refused_before_the_back_end(
    robot: PlrLiquidHandler,
) -> None:
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    before = len(calls(robot))
    with pytest.raises(InvalidParametersError, match="run dry.*200 uL there and 250 uL"):
        await robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 250.0})
    with pytest.raises(InvalidParametersError, match="run dry"):  # the second stroke from A1 would run dry
        await robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1", "A1"], "volume_ul": 150.0})
    with pytest.raises(InvalidParametersError, match="do not fit"):  # 2 x 160 uL into a 300 uL tip
        await robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1", "B1"], "volume_ul": 160.0})
    with pytest.raises(InvalidParametersError, match="above the maximum of 300"):
        robot.resolve("aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 301.0})
    with pytest.raises(InvalidParametersError, match="tip holds 0 uL"):
        await robot.invoke("dispense", {"slot": "plates/2", "wells": ["A1"], "volume_ul": 1.0})
    with pytest.raises(InvalidParametersError, match="above the maximum of 360"):
        await robot.invoke("declare_volume", {"slot": "plates/2", "wells": ["A1"], "volume_ul": 361.0})
    transfer = {
        "source_slot": "plates/1",
        "source_wells": ["A1"],
        "dest_slot": "plates/2",
        "dest_wells": ["A1"],
    }
    await robot.invoke("drop_tips", {})
    before = len(calls(robot))
    await robot.invoke("declare_volume", {"slot": "plates/2", "wells": ["A1"], "volume_ul": 300.0})
    with pytest.raises(InvalidParametersError, match="overflow"):
        await robot.invoke("transfer", {**transfer, "volume_ul": 100.0})
    assert len(calls(robot)) == before


async def test_precheck_refuses_through_a_lab_before_anyone_is_asked() -> None:
    device = await ready()
    await device.disconnect()
    approver = Approver(True)
    ctx = CallContext(actor="pat", source="test", approver=approver)
    lab = Lab("test lab")
    lab.add_device(device)
    async with lab:
        for args in [("load_labware", {"slot": "tips/1", "labware_type": TIPS})]:
            await lab.execute("lh_1", *args, ctx=ctx)
        with pytest.raises(InvalidParametersError, match="nothing is declared in slot 'plates/1'"):
            await lab.submit(
                "lh_1",
                "transfer",
                {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/1", "dest_wells": ["B1"],
                 "volume_ul": 10.0},
                ctx=ctx,
            )  # fmt: skip
        # A simulated bridge is not supervised for being experimental, so nobody was asked at all.
        assert approver.requests == []


async def test_declaring_liquid_needs_a_persons_approval() -> None:
    device = await ready()
    await device.disconnect()
    approver = Approver(False)
    ctx = CallContext(actor="pat", source="test", approver=approver)
    lab = Lab("test lab", policy=SafetyPolicy(supervise_experimental=False))
    lab.add_device(device)
    async with lab:
        approver.answer = True
        await lab.execute("lh_1", "load_labware", {"slot": "plates/1", "labware_type": PLATE}, ctx=ctx)
        approver.answer = False
        job = await lab.execute(
            "lh_1", "declare_volume", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 100.0}, ctx=ctx
        )
        assert job.state is JobState.DENIED
        assert await volumes(device, "plates/1", ["A1"]) == [0.0]
    assert [r.title for r in approver.requests] == ["lh_1.declare_volume"]  # load_labware is low: not asked
    assert "The wells really hold this volume now" in str(approver.requests[0].items)


async def test_wells_not_on_the_labware(robot: PlrLiquidHandler) -> None:
    with pytest.raises(InvalidParametersError, match="no well P24, A13 .*rows A to H and columns 1 to 12"):
        await robot.invoke("read_volumes", {"slot": "plates/1", "wells": ["P24", "A13"]})
    with pytest.raises(InvalidParametersError, match="not one of"):
        robot.resolve("read_volumes", {"slot": "plates/9", "wells": ["A1"]})
    with pytest.raises(InvalidParametersError, match="does not match"):
        robot.resolve("read_volumes", {"slot": "plates/1", "wells": ["a1; DROP"]})


async def test_labware_must_be_on_the_allow_list_and_fit_the_site(robot: PlrLiquidHandler) -> None:
    with pytest.raises(InvalidParametersError, match="not one of"):
        robot.resolve("load_labware", {"slot": "plates/3", "labware_type": "Cos_96_EZWash"})
    with pytest.raises(InvalidParametersError, match="tip rack site; a plate does not fit"):
        await robot.invoke("load_labware", {"slot": "tips/2", "labware_type": PLATE})
    with pytest.raises(InvalidParametersError, match="already declared"):
        await robot.invoke("load_labware", {"slot": "plates/1", "labware_type": PLATE, "labware_id": "other"})
    await robot.invoke(
        "load_labware", {"slot": "plates/1", "labware_type": PLATE, "labware_id": "SRC-1"}
    )  # same
    await robot.invoke("remove_labware", {"slot": "plates/1"})
    assert [e["slot"] for e in await robot.read("deck")] == ["tips/1", "plates/2"]


@pytest.mark.parametrize(
    "labware_id",
    [
        "x" * 65,
        "evil\x1b[2J",
        "line\nbreak",
        "",
        "trailing newline\n",  # '$' in a regular expression matches before it
        "x" * 64 + "\n",
        "right-to-left \u202e override",
        "line \u2028 separator",
        "\u200b",  # zero width: an id nobody can see
        "byte order mark \ufeff",
        "   ",
    ],
)
async def test_hostile_labware_ids_are_refused(robot: PlrLiquidHandler, labware_id: str) -> None:
    with pytest.raises(InvalidParametersError, match="1 to 64 printable"):
        await robot.invoke(
            "load_labware", {"slot": "plates/3", "labware_type": PLATE, "labware_id": labware_id}
        )
    assert "plates/3" not in [e["slot"] for e in await robot.read("deck")]


# ---------------------------------------------------------------------------
# cancellation and stop


async def test_cancellation_finishes_the_transfer_under_way(robot: PlrLiquidHandler) -> None:
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(
        robot.invoke(
            "transfer",
            {"source_slot": "plates/1", "source_wells": ["A1", "B1"], "dest_slot": "plates/2",
             "dest_wells": ["A1", "B1"], "volume_ul": 20.0},
        )
    )  # fmt: skip
    await until(lambda: "pick_up_tips" in calls(robot))
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()  # the first transfer is being finished
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls(robot) == ["pick_up_tips", "aspirate", "dispense", "drop_tips"]
    assert await volumes(robot, "plates/2", ["A1", "B1"]) == [20.0, 0.0]
    assert await robot.read("tips_attached") is False


async def test_a_cancelled_stroke_completes_before_the_cancellation(robot: PlrLiquidHandler) -> None:
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(
        robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 30.0})
    )
    await until(lambda: calls(robot)[-1] == "aspirate")
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await volumes(robot, "plates/1", ["A1"]) == [170.0]  # the stroke happened, and is recorded
    await robot.invoke("dispense", {"slot": "plates/2", "wells": ["A1"], "volume_ul": 30.0})  # still usable


async def test_stop_during_a_stroke_that_does_not_end_raises(robot: PlrLiquidHandler) -> None:
    robot.options.stroke_wait_s = 0.05  # type: ignore[attr-defined]
    await robot.stop()  # idle: returns
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(robot.invoke("pick_up_tips", {"slot": "tips/1"}))
    await until(lambda: calls(robot) == ["pick_up_tips"])
    with pytest.raises(DeviceError, match="cannot halt a stroke") as caught:
        await robot.stop()
    assert "emergency stop button" in (caught.value.hint or "")
    with pytest.raises(DeviceError):
        await robot.invoke("stop_pipetting", {})
    gate.set()
    await task  # the stroke ends, as the robot would end it
    await robot.stop()
    await robot.stop()
    assert await robot.read("tips_attached") is True


async def test_stop_ends_a_transfer_before_its_next_stroke(robot: PlrLiquidHandler) -> None:
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(
        robot.invoke(
            "transfer",
            {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2",
             "dest_wells": ["A1", "A2"], "volume_ul": 20.0},
        )
    )  # fmt: skip
    await until(lambda: calls(robot) == ["pick_up_tips"])
    stopping = asyncio.ensure_future(robot.stop())
    await asyncio.sleep(0.01)
    gate.set()
    await stopping  # the stroke ended within stroke_wait_s: the stop is confirmed
    with pytest.raises(CommandStoppedError, match="halted by a stop after 0 of 2 transfers"):
        await task
    assert calls(robot) == ["pick_up_tips"]
    assert await robot.read("tips_attached") is True


async def test_cancelling_through_a_lab_records_the_stop() -> None:
    device = await ready()
    await device.disconnect()
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("test lab")
    lab.add_device(device)
    async with lab:
        for slot, kind in (("tips/1", TIPS), ("plates/1", PLATE)):
            await lab.execute("lh_1", "load_labware", {"slot": slot, "labware_type": kind}, ctx=ctx)
        await lab.execute(
            "lh_1", "declare_volume", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 100.0}, ctx=ctx
        )
        gate = device.plr.backend.gate = asyncio.Event()
        job = await lab.submit(
            "lh_1",
            "transfer",
            {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/1", "dest_wells": ["B1", "C1"],
             "volume_ul": 10.0},
            ctx=ctx,
        )  # fmt: skip
        await until(lambda: "pick_up_tips" in calls(device))
        cancelling = asyncio.ensure_future(lab.cancel(job.id, ctx=ctx))
        await asyncio.sleep(0.01)
        gate.set()
        await cancelling
        assert job.state is JobState.CANCELLED
        assert job.device_stop is not None and job.device_stop["outcome"] == "stopped"
        # Cancelling finished the transfer under way, then the lab stopped the device; the second never began.
        assert calls(device) == ["pick_up_tips", "aspirate", "dispense", "drop_tips"]


# ---------------------------------------------------------------------------
# failures on the other side: hostile text, unknown outcome


async def test_a_failed_stroke_has_an_unknown_outcome_and_blocks_motion(robot: PlrLiquidHandler) -> None:
    async def failing(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("firmware \x1b[31mER99\x00\u2028\u202e " + "z" * 10_000)

    await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    robot.plr.backend.aspirate = failing
    with pytest.raises(DeviceError, match="outcome unknown") as caught:
        await robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 10.0})
    error = caught.value
    assert error.details["outcome"] == "unknown"
    assert len(error.message) < 500 and not re.search(r"[\x00-\x1f]", error.message)
    assert error.message.isprintable()  # no line or direction changing characters either
    assert "reconnects" in (error.hint or "")
    with pytest.raises(InterlockError, match="outcome is unknown"):
        await robot.invoke("drop_tips", {})
    with pytest.raises(InterlockError, match="outcome is unknown"):
        await robot.precheck("load_labware", {"slot": "plates/3", "labware_type": PLATE})
    assert len(await robot.invoke("read_volumes", {"slot": "plates/1", "wells": ["A1"]})) == 1  # reads work
    # Nobody knows whether the robot came to rest (see the time-out test below): the stop is not confirmed.
    for _ in range(2):
        with pytest.raises(DeviceError, match="cannot confirm that the robot is at rest: aspirate A1 failed"):
            await robot.stop()
    with pytest.raises(InterlockError, match="outcome is unknown"):  # nor does direct use get past the latch
        await robot.invoke("remove_labware", {"slot": "plates/2"})
    await robot.disconnect()
    await robot.connect()  # an operator's reconnect starts from an empty deck
    assert await robot.read("deck") == []
    assert await robot.read("tips_attached") is False


async def test_per_channel_errors_are_reported_bounded(robot: PlrLiquidHandler) -> None:
    errors_module = importlib.import_module("pylabrobot.liquid_handling.errors")

    async def failing(*args: Any, **kwargs: Any) -> None:
        raise errors_module.ChannelizedError({0: RuntimeError("no tip\x07" + "!" * 1000)})

    robot.plr.backend.pick_up_tips = failing
    with pytest.raises(DeviceError, match="errors per channel") as caught:
        await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    text = caught.value.details["channel_errors"]["0"]
    assert text.startswith("RuntimeError: no tip") and len(text) <= 180 and "\x07" not in text


# ---------------------------------------------------------------------------
# configuration


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"backend": "hamilton_starplus"}, "unknown PyLabRobot back end"),
        ({"backend": "os:system"}, "cannot import|not a PyLabRobot"),
        ({"backend": "pylabrobot.resources:Plate"}, "not a PyLabRobot liquid-handler back end"),
        ({"deck": "tecan_evo_150"}, "unknown PyLabRobot deck"),
        ({"backend": "tecan_evo", "deck": "pylabrobot.resources:EVO150Deck"}, "no trash area"),
        # a built-in back end only with the deck of its own robot
        ({"deck": "pylabrobot.resources:EVO150Deck"}, "drives a HamiltonSTARDeck, but .* is a TecanDeck"),
        ({"deck": "opentrons_ot2", "carriers": []}, "drives a HamiltonSTARDeck, but .* is a OTDeck"),
        ({"backend": "hamilton_vantage"}, "drives a VantageDeck"),
        ({"backend": "hamilton_nimbus"}, "drives a NimbusDeck"),
        # references that fail when they are imported or called: a ConfigurationError, not a raw exception
        ({"deck": "pylabrobot.resources:VantageDeck"}, "cannot be created: TypeError"),
        ({"deck": "pylabrobot.resources.falcon:Deck"}, "cannot import .*NotImplementedError"),
        ({"backend": "pylabrobot.resources.falcon:Backend"}, "cannot import .*NotImplementedError"),
        ({"deck": "pylabrobot.resources:set_tip_tracking"}, "cannot be created: TypeError"),
        ({"deck": "pylabrobot.resources:Plate"}, "is not a PyLabRobot deck"),
        ({"deck": "builtins:dict"}, "is not a PyLabRobot deck"),
        (
            {"carriers": [{"name": "labmux_1", "type": "TIP_CAR_480_A00", "rails": 3}, RAIL["carriers"][1]]},
            "carrier name 'labmux_1' is reserved",
        ),
        ({"labware_types": [TIPS]}, "at least one tip rack and one plate"),
        ({"labware_types": [TIPS, "Cor_96_wellplate_360ul_Fb"]}, "deprecated"),
        ({"labware_types": [TIPS, "__import__"]}, "cannot be used|not a labware definition"),
        ({"labware_types": [TIPS, PLATE, "TIP_CAR_480_A00"]}, "only tip racks and plates"),
        ({"carriers": []}, "no carriers are configured"),
        ({"carriers": [{"name": "c", "type": "MFX_CAR_L5_base", "rails": 3}]}, "cannot be used"),
        ({"carriers": [{"name": "c", "type": "Cor_96_wellplate_360ul_Fb", "rails": 3}]}, "deprecated"),
        (
            {"carriers": [{"name": "c", "type": "cor_96_wellplate_360uL_Fb", "rails": 3}]},
            "not a tip or plate carrier",
        ),
    ],
)
def test_configuration_is_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        make(**changes)


def test_carriers_do_not_apply_to_a_slot_deck() -> None:
    with pytest.raises(ConfigurationError, match="'carriers' do not apply"):
        make(SLOTTED, carriers=RAIL["carriers"])


def test_unknown_options_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="backend_kwargs"):
        make(backend_kwargs={"x": 1})


@pytest.mark.skipif(
    importlib.util.find_spec("usb") is not None, reason="pyusb installed: would look for a robot"
)
async def test_a_missing_hardware_extra_is_named_at_connect() -> None:
    device = PlrLiquidHandler("lh_1", options=RAIL)
    assert not device.simulated
    # Certain, because the bridge looked for the extra's modules itself: a ConfigurationError (installing
    # is what helps, retrying is not), with the extra in the hint whatever PyLabRobot's message says.
    with pytest.raises(ConfigurationError, match="usb, libusb_package cannot be imported.*pyusb") as caught:
        await device.connect()
    assert caught.value.hint == "Install PyLabRobot's hardware extra: pip install 'pylabrobot[usb]'."
    assert device.plr is None


async def test_backend_options_reach_only_the_constructor(capsys: pytest.CaptureFixture[str]) -> None:
    device = PlrLiquidHandler(
        "lh_1", options={**RAIL, "backend": CHATTERBOX, "backend_options": {"num_channels": 4}}
    )
    await device.connect()
    assert device.plr.backend.num_channels == 4
    assert device.identity == {"pylabrobot_version": "0.2.2", "backend": "LiquidHandlerChatterboxBackend"}
    with pytest.raises(ConfigurationError, match="rejected its options"):
        await PlrLiquidHandler(
            "lh_2", options={**RAIL, "backend": CHATTERBOX, "backend_options": {"x": 1}}
        ).connect()
    await device.disconnect()


async def test_a_transfer_with_pylabrobots_chatterbox_back_end(capsys: pytest.CaptureFixture[str]) -> None:
    device = PlrLiquidHandler("lh_1", options={**RAIL, "backend": CHATTERBOX})
    await device.connect()
    for slot, kind in (("tips/1", TIPS), ("plates/1", PLATE)):
        await device.invoke("load_labware", {"slot": slot, "labware_type": kind})
    await device.invoke("declare_volume", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 100.0})
    result = await device.invoke(
        "transfer",
        {
            "source_slot": "plates/1",
            "source_wells": ["A1"],
            "dest_slot": "plates/1",
            "dest_wells": ["B1"],
            "volume_ul": 40.0,
        },
    )
    assert result == {"transfer_count": 1, "tips_used_count": 1}
    await device.disconnect()
    printed = capsys.readouterr().out
    for line in (
        "Picking up tips:",
        "Aspirating:",
        "Dispensing:",
        "Dropping tips:",
        "Stopping the liquid handler.",
    ):
        assert line in printed
    assert "labmux_5_well_B1" in printed


async def test_the_recording_back_end_prints_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    device = await ready()
    await device.invoke(
        "transfer",
        {
            "source_slot": "plates/1",
            "source_wells": ["A1"],
            "dest_slot": "plates/2",
            "dest_wells": ["A1"],
            "volume_ul": 5.0,
        },
    )
    await device.disconnect()
    assert capsys.readouterr() == ("", "")


async def test_the_documented_configuration_builds_and_runs_in_simulation(tmp_path: Path) -> None:
    page = (Path(__file__).parents[1] / "docs" / "drivers" / "pylabrobot.md").read_text()
    block = re.search(r"```yaml\n(.*?)```", page, re.S)
    assert block is not None
    config = yaml.safe_load(block.group(1))
    for device in config["devices"].values():
        device["options"]["time_scale"] = 100_000.0
        try:
            registry.get("drivers", device["driver"])
        except Exception:  # not registered yet: refer to the class directly
            device["driver"] = "labmux.drivers.pylabrobot_bridge:PlrLiquidHandler"
    parsed, _ = load_config(config)
    lab = build_lab(parsed, simulate=True)
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    async with lab:
        (device_id,) = config["devices"]
        await lab.execute(device_id, "load_labware", {"slot": "tips/1", "labware_type": TIPS}, ctx=ctx)
        assert (await lab.read(device_id, ["deck"]))["deck"]["value"][0]["slot"] == "tips/1"
        # What the page says the example does: time for the robot to initialise, the pinned version,
        # flow rates the robot accepts, motion at high risk.
        device = lab.devices[device_id]
        assert lab.connect_timeout_s(device_id) == 600  # this device's own, not the lab's
        assert lab.policy.connect_timeout_s == 20
        assert device.expect_identity == {"pylabrobot_version": "0.2.2"}
        flow = device.commands["aspirate"].params["properties"]["flow_rate_ul_s"]["anyOf"][0]
        assert (flow["minimum"], flow["maximum"]) == (2, 500)
        assert {device.commands[name].risk.label for name in ("pick_up_tips", "transfer")} == {"high"}
        assert device.options.stroke_timeout_s == 600  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# conformance


async def test_conformance_of_the_class() -> None:
    report = await check_driver(PlrLiquidHandler, options=RAIL)
    assert report.ok, report.summary()
    # The bridge cannot know which robot is behind PyLabRobot, so it passes the capability's whole
    # flow-rate range through; the kit says so, and the documentation tells a site to narrow it.
    assert sorted(f.where for f in report.findings) == [
        "pylabrobot.liquid_handler.aspirate.flow_rate_ul_s",
        "pylabrobot.liquid_handler.dispense.flow_rate_ul_s",
    ]
    assert all(f.level == "warning" and "narrow it" in f.message for f in report.findings)


async def test_conformance_with_a_declared_deck() -> None:
    device = await ready(time_scale=1000.0)
    report = await check_driver(
        device,
        exercise={
            "load_labware": {"slot": "tips/2", "labware_type": TIPS},
            "remove_labware": {"slot": "tips/5"},
            "declare_volume": {"slot": "plates/1", "wells": ["A1"], "volume_ul": 300.0},
            "transfer": {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/1",
                         "dest_wells": ["B1"], "volume_ul": 10.0},
            "pick_up_tips": {"slot": "tips/1"},
            "aspirate": {"slot": "plates/1", "wells": ["A1"], "volume_ul": 10.0},
            "dispense": {"slot": "plates/1", "wells": ["C1"], "volume_ul": 10.0},
            "drop_tips": {},
        },
    )  # fmt: skip
    assert report.ok, report.summary()
    assert report.not_exercised == []
    assert set(report.not_cancelled) <= {"pick_up_tips", "aspirate", "dispense", "drop_tips"}, (
        report.summary()
    )


# ---------------------------------------------------------------------------
# what the published interface says


def test_the_published_descriptions_say_what_this_robot_cannot_do() -> None:
    """Callers are shown the capability's descriptions, not this driver's docstrings."""
    device = make()
    stop = device.descriptor().to_dict()["commands"]["stop_pipetting"]["description"]
    assert stop.startswith("Halt the pipetting head where it is.")  # the capability's promise ...
    assert "the head CANNOT be halted where it is" in stop  # ... and what is true of this robot
    for name in ("pick_up_tips", "drop_tips", "aspirate", "dispense", "transfer"):
        assert "cannot be halted from software" in device.commands[name].description, name
    assert "not a sensor reading" in device.properties["tips_attached"].description
    assert set(DEVICE_NOTES) <= set(device.commands) | set(device.properties)
    assert "cannot be halted from software" in device.description


# ---------------------------------------------------------------------------
# truth: unknown outcomes, cancellation, calls that never answer


async def test_after_a_time_out_in_the_back_end_no_stop_is_confirmed() -> None:
    """A time-out of PyLabRobot is not the end of the stroke.

    PyLabRobot's Hamilton back ends raise ``TimeoutError`` when a firmware command outlasts their read
    time-out (0.2.2: hamilton/base.py, ``_reading_thread_main``) and send nothing that would stop it.
    """
    device = await ready()
    await device.disconnect()
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("test lab")
    lab.add_device(device)
    async with lab:
        for slot, kind in (("tips/1", TIPS), ("plates/1", PLATE)):
            await lab.execute("lh_1", "load_labware", {"slot": slot, "labware_type": kind}, ctx=ctx)
        await lab.execute(
            "lh_1", "declare_volume", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 100.0}, ctx=ctx
        )
        await lab.execute("lh_1", "pick_up_tips", {"slot": "tips/1"}, ctx=ctx)

        async def times_out(*args: Any, **kwargs: Any) -> None:
            raise TimeoutError("Timeout while waiting for response to command C0ASid0042at0&tm1 0.")

        device.plr.backend.aspirate = times_out
        job = await lab.execute(
            "lh_1", "aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 50.0}, ctx=ctx
        )
        assert job.state is JobState.FAILED and job.error is not None
        assert (
            "it may still be carrying the stroke out; outcome unknown (TimeoutError" in job.error["message"]
        )
        assert job.error["code"] == "outcome_unknown"
        assert job.error["details"]["robot_may_still_be_moving"] is True
        assert "emergency stop button" in job.error["hint"]
        assert device.state is DeviceState.ERROR  # out of service until an operator reconnects it
        summary = await lab.emergency_stop("test", ctx=ctx)
        assert summary["devices"]["lh_1"]["outcome"] == "failed"
        assert "cannot confirm that the robot is at rest" in summary["devices"]["lh_1"]["error"]
        assert "NOT ALL DEVICES CONFIRMED A SAFE STATE" in summary["warning"]
        assert "message" not in summary  # nothing says that all is well


async def test_the_robots_own_advice_survives_an_unknown_outcome_under_a_lab() -> None:
    """The lab words an unknown outcome its own way but keeps the bridge's hint ahead of its own."""
    device = await ready(stroke_timeout_s=0.05)
    await device.disconnect()
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("test lab")
    lab.add_device(device)
    async with lab:
        await lab.execute("lh_1", "load_labware", {"slot": "tips/1", "labware_type": TIPS}, ctx=ctx)
        device.plr.backend.gate = asyncio.Event()  # never set: the answer never comes
        job = await lab.execute("lh_1", "pick_up_tips", {"slot": "tips/1"}, ctx=ctx)
        assert job.error is not None and job.error["code"] == "outcome_unknown"
        assert "emergency stop button" in job.error["hint"]
        assert "must look at the instrument" in job.error["hint"]
        assert device.state is DeviceState.ERROR
        device.plr.backend.gate.set()


async def test_an_emergency_stop_during_a_stroke_that_does_not_end_calls_nothing_safe() -> None:
    # stop() gives up on the stroke after stroke_wait_s, long before the lab gives up on stop().
    device = await ready(stroke_wait_s=0.2)
    await device.disconnect()
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("test lab", policy=SafetyPolicy(stop_timeout_s=3.0))
    lab.add_device(device)
    async with lab:
        await lab.execute("lh_1", "load_labware", {"slot": "tips/1", "labware_type": TIPS}, ctx=ctx)
        gate = device.plr.backend.gate = asyncio.Event()
        job = await lab.submit("lh_1", "pick_up_tips", {"slot": "tips/1"}, ctx=ctx)
        await until(lambda: "pick_up_tips" in calls(device))
        summary = await lab.emergency_stop("test", ctx=ctx)
        assert summary["devices"]["lh_1"]["outcome"] == "failed"
        assert "still finishing its current stroke" in summary["devices"]["lh_1"]["error"]
        assert "NOT ALL DEVICES CONFIRMED A SAFE STATE" in summary["warning"]
        assert summary["jobs_still_running"] == [job.id]  # the command is over when its stroke is
        assert not job.finished
        gate.set()  # the robot ends the stroke by itself
        assert await job.wait(2)
        assert job.state is JobState.CANCELLED
        assert calls(device) == ["pick_up_tips"]


async def test_a_second_cancellation_ends_a_transfer_and_leaves_nothing_running(
    robot: PlrLiquidHandler,
) -> None:
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(
        robot.invoke(
            "transfer",
            {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2",
             "dest_wells": ["A1", "A2"], "volume_ul": 20.0, "mix_after_count": 3},
        )
    )  # fmt: skip
    await until(lambda: calls(robot) == ["pick_up_tips"])
    task.cancel()  # "finish the transfer under way"
    await asyncio.sleep(0.01)
    task.cancel()  # asked again: before the next stroke, then
    await asyncio.sleep(0.01)
    assert not task.done()  # the command does not return while a stroke of its own is under way
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.02)
    assert calls(robot) == ["pick_up_tips"]  # nothing was sent after the command had ended
    assert await robot.read("tips_attached") is True
    await robot.invoke("drop_tips", {"slot": "tips/1"})  # and the device is in a defined state


async def test_what_a_cancelled_stroke_did_is_still_on_record(robot: PlrLiquidHandler) -> None:
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(robot.invoke("pick_up_tips", {"slot": "tips/1"}))
    await until(lambda: calls(robot) == ["pick_up_tips"])
    task.cancel()
    task.cancel()  # however often: the command waits for its stroke
    await asyncio.sleep(0.01)
    assert not task.done()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await robot.read("tips_attached") is True
    await robot.invoke("drop_tips", {"slot": "tips/1"})  # back to where it came from: that is known
    assert robot.plr.backend.calls[-1][1]["resources"] == ["labmux_0_tipspot_A1"]


async def test_a_call_that_never_answers_is_given_up_and_counts_as_unknown() -> None:
    device = await ready(stroke_timeout_s=0.05, stroke_wait_s=0.05)
    device.plr.backend.gate = asyncio.Event()  # never set: the answer never comes
    with pytest.raises(OutcomeUnknownError, match="gave no answer within 0.05 s; outcome unknown") as caught:
        await device.invoke("pick_up_tips", {"slot": "tips/1"})
    assert caught.value.details == {"outcome": "unknown", "robot_may_still_be_moving": True}
    with pytest.raises(InterlockError, match="pick_up_tips got no answer within 0.05 s"):
        await device.precheck("drop_tips", {})
    with pytest.raises(DeviceError, match="still finishing its current stroke"):
        await device.stop()  # the call is still out there, and was not cancelled
    assert calls(device) == ["pick_up_tips"]
    await device.disconnect()


async def test_closing_the_lab_does_not_wait_for_ever_for_a_call_that_never_answers() -> None:
    device = await ready(stroke_timeout_s=0.1)
    await device.disconnect()
    ctx = CallContext(actor="pat", source="test", approver=Approver(True))
    lab = Lab("test lab")
    lab.add_device(device)
    await lab.start()
    await lab.execute("lh_1", "load_labware", {"slot": "tips/1", "labware_type": TIPS}, ctx=ctx)
    device.plr.backend.gate = asyncio.Event()  # never set
    job = await lab.submit("lh_1", "pick_up_tips", {"slot": "tips/1"}, ctx=ctx)
    await until(lambda: "pick_up_tips" in calls(device))
    async with asyncio.timeout(5):
        await lab.close()  # cancels the job, which sees its stroke out - for stroke_timeout_s at most
    assert job.state is JobState.CANCELLED


async def test_a_disconnect_under_a_stroke_ends_the_command_with_an_unknown_outcome(
    robot: PlrLiquidHandler,
) -> None:
    robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(robot.invoke("pick_up_tips", {"slot": "tips/1"}))
    await until(lambda: calls(robot) == ["pick_up_tips"])
    await robot.disconnect()
    with pytest.raises(OutcomeUnknownError, match="the connection was closed under it; outcome unknown"):
        await task


async def test_a_failure_inside_a_transfer_says_how_far_it_got(robot: PlrLiquidHandler) -> None:
    dispense, sent = robot.plr.backend.dispense, []

    async def second_dispense_fails(ops: Any, use_channels: Any, **kwargs: Any) -> None:
        sent.append(ops[0].resource.name)
        if len(sent) == 2:
            raise RuntimeError("ER22 clot detected")
        await dispense(ops, use_channels, **kwargs)

    robot.plr.backend.dispense = second_dispense_fails
    with pytest.raises(
        DeviceError, match=r"dispense A2 \(after 1 of 3 transfers\): it failed; outcome unknown"
    ):
        await robot.invoke(
            "transfer",
            {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2",
             "dest_wells": ["A1", "A2", "A3"], "volume_ul": 10.0},
        )  # fmt: skip
    assert calls(robot) == ["pick_up_tips", "aspirate", "dispense", "drop_tips", "pick_up_tips", "aspirate"]
    assert await volumes(robot, "plates/2", ["A1", "A2", "A3"]) == [10.0, 0.0, 0.0]


async def test_while_a_tip_is_picked_up_or_returned_the_confirmed_state_is_reported(
    robot: PlrLiquidHandler,
) -> None:
    """PyLabRobot's tip trackers answer has_tip from their pending state and get_tip() from the confirmed one."""
    transfer = {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2",
                "dest_wells": ["A1"], "volume_ul": 10.0}  # fmt: skip
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(robot.invoke("pick_up_tips", {"slot": "tips/1"}))
    await until(lambda: calls(robot) == ["pick_up_tips"])
    assert await robot.read("tips_attached") is False  # not before the robot has confirmed it
    assert (await robot.read_all(["tips_attached"]))["tips_attached"] == {"value": False}
    await robot.precheck("drop_tips", {})  # what a request submitted now is checked against
    await robot.precheck("transfer", transfer)
    gate.set()
    await task
    assert await robot.read("tips_attached") is True
    gate.clear()
    task = asyncio.ensure_future(robot.invoke("drop_tips", {"slot": "tips/1"}))
    await until(lambda: calls(robot)[-1] == "drop_tips")
    assert await robot.read("tips_attached") is True  # on the head until the robot has confirmed the drop
    with pytest.raises(InterlockError, match="a tip is already on the pipetting head"):
        await robot.precheck("transfer", transfer)
    gate.set()
    await task
    assert await robot.read("tips_attached") is False


async def test_nothing_is_declared_while_a_stroke_is_under_way(robot: PlrLiquidHandler) -> None:
    gate = robot.plr.backend.gate = asyncio.Event()
    task = asyncio.ensure_future(robot.invoke("pick_up_tips", {"slot": "tips/1"}))
    await until(lambda: calls(robot) == ["pick_up_tips"])
    for name, params in (
        ("declare_volume", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 5.0}),
        ("load_labware", {"slot": "plates/3", "labware_type": PLATE}),
        ("remove_labware", {"slot": "tips/1"}),
    ):
        with pytest.raises(DeviceBusyError, match="a stroke is still under way"):
            await robot.invoke(name, params)
    gate.set()
    await task
    assert await volumes(robot, "plates/1", ["A1"]) == [200.0]


# ---------------------------------------------------------------------------
# tips


async def test_a_tip_that_was_returned_to_its_rack_is_not_handed_out_as_unused(
    robot: PlrLiquidHandler,
) -> None:
    def picked() -> list[str]:
        return [c["resources"][0] for n, c in robot.plr.backend.calls if n == "pick_up_tips"]

    await robot.invoke("pick_up_tips", {"slot": "tips/1"})  # A1
    await robot.invoke("drop_tips", {"slot": "tips/1"})  # back into A1: it has been on the head
    await robot.invoke(
        "transfer",
        {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2", "dest_wells": ["A1"],
         "volume_ul": 10.0},
    )  # fmt: skip
    assert picked() == ["labmux_0_tipspot_A1", "labmux_0_tipspot_B1"]  # "fresh tips for every transfer"
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})  # the next unused tip
    assert picked()[-1] == "labmux_0_tipspot_C1"
    await robot.invoke("drop_tips", {})
    await robot.invoke("pick_up_tips", {"slot": "tips/1", "wells": ["A1"]})  # named: the caller's decision
    await robot.invoke("drop_tips", {"slot": "tips/1"})
    await robot.invoke("remove_labware", {"slot": "tips/1"})
    await robot.invoke("load_labware", {"slot": "tips/1", "labware_type": TIPS})  # a fresh rack
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    assert picked()[-1] == "labmux_0_tipspot_A1"


async def test_a_tip_goes_back_only_into_a_rack_of_its_own_kind() -> None:
    big = "hamilton_96_tiprack_1000uL_filter"
    device = make(labware_types=[TIPS, big, PLATE])
    await device.connect()
    for slot, kind in (("tips/1", TIPS), ("tips/2", big), ("tips/3", TIPS)):
        await device.invoke("load_labware", {"slot": slot, "labware_type": kind})
    await device.invoke("pick_up_tips", {"slot": "tips/2", "wells": ["A1"]})
    await device.invoke("drop_tips", {})  # A1 of the 1000 uL rack is empty now
    await device.invoke("pick_up_tips", {"slot": "tips/1"})  # a 300 uL tip
    with pytest.raises(InvalidParametersError, match="does not belong into the rack in slot 'tips/2'"):
        await device.invoke("drop_tips", {"slot": "tips/2", "wells": ["A1"]})  # PyLabRobot would do it
    with pytest.raises(InvalidParametersError, match="still holds a tip"):
        await device.invoke("drop_tips", {"slot": "tips/3", "wells": ["A1"]})  # same kind, but occupied
    await device.invoke("remove_labware", {"slot": "tips/1"})  # where the tip came from is forgotten
    with pytest.raises(InvalidParametersError, match="does not belong into the rack in slot 'tips/3'"):
        await device.invoke("drop_tips", {"slot": "tips/3", "wells": ["A1"]})
    assert calls(device)[-1] == "pick_up_tips"  # none of this reached the back end
    await device.invoke("drop_tips", {})  # the waste takes any tip
    await device.disconnect()


async def test_tips_the_back_end_cannot_pick_up_are_refused_before_anything_is_sent(
    robot: PlrLiquidHandler,
) -> None:
    """PyLabRobot's STAR and Vantage back ends answer False for tips that are not Hamilton's (and for 4 and
    5 mL tips), its EVO back end for tips that are not Tecan's; LiquidHandler.pick_up_tips then raises."""
    robot.plr.backend.can_pick_up_tip = lambda channel, tip: False
    with pytest.raises(InvalidParametersError, match="cannot pick up the tips in slot 'tips/1'"):
        await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    with pytest.raises(InvalidParametersError, match="its back end refuses this kind of tip"):
        await robot.invoke("pick_up_tips", {"slot": "tips/1", "wells": ["C3"]})
    with pytest.raises(InvalidParametersError, match="cannot pick up the tips"):
        await robot.precheck(
            "transfer",
            {"source_slot": "plates/1", "source_wells": ["A1"], "dest_slot": "plates/2", "dest_wells": ["A1"],
             "volume_ul": 10.0},
        )  # fmt: skip
    assert calls(robot) == []
    del robot.plr.backend.can_pick_up_tip
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})  # no failed stroke: the device stayed in service


# ---------------------------------------------------------------------------
# connecting: what is checked before the robot moves, and what a failed set-up leaves behind


class PortBackend(LiquidHandlerBackend):  # type: ignore[misc]
    """What PyLabRobot's Hamilton back ends do with their USB port (0.2.2: hamilton/base.py, STAR_backend.py).

    ``setup()`` opens the port and then talks to the firmware, which initialises and moves the robot;
    ``stop()`` closes the port and raises if it was never open.  The port can be held only once.
    """

    open_now: ClassVar[list[PortBackend]] = []
    log: ClassVar[list[str]] = []

    def __init__(self, mode: str = "works") -> None:
        super().__init__()
        self.mode = mode

    @property
    def num_channels(self) -> int:
        return 0 if self.mode == "no_channels" else 8

    def can_pick_up_tip(self, channel_idx: int, tip: Any) -> bool:
        return True

    async def setup(self) -> None:
        await super().setup()
        if PortBackend.open_now:
            raise RuntimeError("USB device busy: another connection holds it")
        PortBackend.open_now.append(self)
        PortBackend.log.append("opened")
        if self.mode == "fails":
            raise RuntimeError("firmware error ER05\x1b[0m during initialisation")
        if self.mode == "slow":
            await asyncio.sleep(3600)  # C0VI: PyLabRobot waits up to 300 s for it
        PortBackend.log.append("initialised")

    async def stop(self) -> None:
        if self not in PortBackend.open_now:
            raise ValueError("USB device was not connected.")
        PortBackend.open_now.remove(self)
        PortBackend.log.append("closed")

    async def _stroke(self, *args: Any, **kwargs: Any) -> None:
        PortBackend.log.append("stroke")

    pick_up_tips = drop_tips = aspirate = dispense = _stroke
    pick_up_tips96 = drop_tips96 = aspirate96 = dispense96 = _stroke
    pick_up_resource = move_picked_up_resource = drop_resource = _stroke


@pytest.fixture
def port() -> Iterator[type[PortBackend]]:
    PortBackend.open_now.clear()
    PortBackend.log.clear()
    yield PortBackend
    PortBackend.open_now.clear()


def port_device(mode: str = "works") -> PlrLiquidHandler:
    options = {**RAIL, "backend": f"{__name__}:PortBackend", "backend_options": {"mode": mode}}
    return PlrLiquidHandler("lh_1", options=options)


async def test_the_pinned_identity_is_checked_before_the_back_end_touches_the_robot(
    port: type[PortBackend],
) -> None:
    device = port_device()
    device.expect_identity = {"pylabrobot_version": "9.9.9"}  # the version somebody checked the deck with
    with pytest.raises(IdentityMismatchError, match="pylabrobot_version is .*, expected '9.9.9'"):
        await device.connect()
    assert port.log == []  # neither opened nor initialised: the other version never drove the robot
    assert device.state is DeviceState.ERROR and device.plr is None
    device.expect_identity = {"pylabrobot_version": "0.2.*", "backend": "PortBackend"}
    await device.connect()
    assert port.log == ["opened", "initialised"]
    await device.disconnect()
    assert port.log == ["opened", "initialised", "closed"]


async def test_a_set_up_that_fails_or_is_cut_short_closes_what_it_opened(port: type[PortBackend]) -> None:
    device = port_device("fails")
    with pytest.raises(
        CommunicationError, match="could not set up the back end: RuntimeError: firmware error ER05"
    ) as caught:
        await device.connect()
    assert caught.value.message.isprintable() and "moved before this error" in (caught.value.hint or "")
    assert port.log == ["opened", "closed"] and port.open_now == []

    # The lab's connect time-out cancels a set-up that takes longer (an initialisation takes minutes).
    slow = port_device("slow")
    lab = Lab("test lab", policy=SafetyPolicy(connect_timeout_s=0.05))
    lab.add_device(slow)
    outcome = await lab.start()
    assert "did not connect within" in (outcome["lh_1"] or {})["message"]
    assert port.log[-2:] == ["opened", "closed"] and port.open_now == []
    await lab.close()

    # ... so a later connect finds the port free.
    working = port_device()
    await working.connect()
    assert port.open_now == [working.plr.backend]
    # connect() on a device in the error state (no disconnect in between) closes the old connection first.
    working.state = DeviceState.ERROR
    await working.connect()
    assert port.log[-3:] == ["closed", "opened", "initialised"] and len(port.open_now) == 1
    await working.disconnect()
    assert port.open_now == []


class NimbusDeckWithTrash(importlib.import_module("pylabrobot.resources").NimbusDeck):  # type: ignore[misc]
    """PyLabRobot's Nimbus deck has no trash area; a site that uses a Nimbus brings a deck like this one."""

    def __init__(self) -> None:
        super().__init__()
        resources = importlib.import_module("pylabrobot.resources")
        trash = resources.Trash("trash", size_x=0, size_y=100, size_z=0)
        self.assign_child_resource(trash, location=resources.Coordinate(0, 0, 0))


async def test_a_nimbus_is_not_left_to_reconnect_and_set_itself_up_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PyLabRobot creates NimbusBackend with auto_reconnect=True: it then runs its set-up again by itself."""
    nimbus = importlib.import_module("pylabrobot.liquid_handling.backends.hamilton.nimbus_backend")
    created_with: list[bool] = []

    async def setup(self: Any) -> None:
        created_with.append(self.auto_reconnect)
        raise ConnectionRefusedError("no robot here")

    monkeypatch.setattr(nimbus.NimbusBackend, "setup", setup)
    options = {**RAIL, "backend": "hamilton_nimbus", "deck": f"{__name__}:NimbusDeckWithTrash"}
    for backend_options in ({"host": "127.0.0.1"}, {"host": "127.0.0.1", "auto_reconnect": True}):
        device = PlrLiquidHandler("lh_1", options={**options, "backend_options": backend_options})
        with pytest.raises(CommunicationError, match="ConnectionRefusedError: no robot here"):
            await device.connect()
    assert created_with == [False, True]  # the bridge's default; the operator's explicit choice


async def test_a_back_end_without_single_channels_is_refused_at_connect(port: type[PortBackend]) -> None:
    device = port_device("no_channels")
    with pytest.raises(CommunicationError, match="reports no pipetting channel"):
        await device.connect()
    assert port.open_now == [] and device.plr is None


# ---------------------------------------------------------------------------
# reach and robustness


async def test_what_pylabrobot_refuses_to_put_on_the_deck_is_a_labmux_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = await ready(SLOTTED)

    def refuse(resource: Any, slot: int) -> None:
        raise ValueError("Spot 4 is already\x1b[2J occupied")

    monkeypatch.setattr(device.plr.deck, "assign_child_at_slot", refuse)
    with pytest.raises(
        InvalidParametersError, match="PyLabRobot does not accept .* in slot '4': ValueError: Spot 4"
    ) as caught:
        await device.invoke("load_labware", {"slot": "4", "labware_type": PLATE})
    assert caught.value.message.isprintable()
    assert [entry["slot"] for entry in await device.read("deck")] == ["1", "2", "3"]
    await device.disconnect()


async def test_tracking_is_switched_on_again_before_every_stroke(robot: PlrLiquidHandler) -> None:
    resources = importlib.import_module("pylabrobot.resources")
    resources.set_tip_tracking(False)  # the switches are process-wide: another user of PyLabRobot
    resources.set_volume_tracking(False)
    try:
        await robot.invoke("pick_up_tips", {"slot": "tips/1"})
        await robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 200.0})
        assert await volumes(robot, "plates/1", ["A1"]) == [0.0]  # counted all the same
        with pytest.raises(InvalidParametersError, match="run dry"):
            await robot.invoke("aspirate", {"slot": "plates/1", "wells": ["A1"], "volume_ul": 100.0})
        assert calls(robot) == ["pick_up_tips", "aspirate"]
    finally:
        resources.set_tip_tracking(True)
        resources.set_volume_tracking(True)


async def test_a_stroke_that_could_not_end_in_time_is_refused(robot: PlrLiquidHandler) -> None:
    await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    stroke = {"slot": "plates/1", "wells": ["A1"], "volume_ul": 100.0}
    with pytest.raises(InvalidParametersError, match="takes longer than the 600 s"):
        await robot.invoke("aspirate", {**stroke, "flow_rate_ul_s": 0.1})  # 1000 s
    with pytest.raises(InvalidParametersError, match="takes longer"):
        await robot.precheck("dispense", {**stroke, "flow_rate_ul_s": 1e-9})
    assert calls(robot) == ["pick_up_tips"]
    await robot.invoke("aspirate", {**stroke, "flow_rate_ul_s": 0.5})  # 200 s: sent


async def test_the_hint_names_the_rows_of_a_plate_with_more_than_26_rows() -> None:
    plate = "DeepWell_Greiner_1536_Well"
    device = make(labware_types=[TIPS, PLATE, plate])
    await device.connect()
    await device.invoke("load_labware", {"slot": "plates/1", "labware_type": plate})
    with pytest.raises(InvalidParametersError, match="has no well AG1") as caught:
        await device.invoke("read_volumes", {"slot": "plates/1", "wells": ["AF48", "AG1"]})
    assert caught.value.hint == "It has rows A to AF and columns 1 to 48."
    await device.disconnect()


def test_without_pylabrobot_the_error_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [n for n in sys.modules if n == "pylabrobot" or n.startswith("pylabrobot.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "pylabrobot", None)  # importing it now fails as if it were absent
    with pytest.raises(ConfigurationError, match="PyLabRobot is not installed") as caught:
        make()
    assert caught.value.hint == "Install it with pip install 'labmux[pylabrobot]'."
    with pytest.raises(ConfigurationError) as caught:
        recording_backend()
    assert "pip install 'labmux[pylabrobot]'" in (caught.value.hint or "")


def test_a_pylabrobot_that_fails_while_it_is_imported_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PyLabRobot reads pylabrobot.ini / pylabrobot.json from the working directory (or above) at import."""
    (tmp_path / "pylabrobot.ini").write_text("[something_else]\nx = 1\n")
    monkeypatch.chdir(tmp_path)
    load_plr_config = importlib.import_module("pylabrobot.config").load_config
    with pytest.raises(ValueError, match="No loader could load file") as raised:  # what the import would do
        load_plr_config("pylabrobot")

    def failing_import(name: str) -> Any:
        raise raised.value

    monkeypatch.setattr(importlib, "import_module", failing_import)
    with pytest.raises(ConfigurationError, match="could not be imported: ValueError: No loader") as caught:
        make()
    assert "pylabrobot.ini" in (caught.value.hint or "")


async def test_a_close_that_hangs_does_not_hang_the_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = importlib.import_module("labmux.drivers.pylabrobot_bridge")
    monkeypatch.setattr(bridge, "_CLOSE_WAIT_S", 0.05)
    device = await ready()

    async def hangs() -> None:
        await asyncio.sleep(3600)

    device.plr.backend.stop = hangs
    async with asyncio.timeout(5):
        await device.disconnect()
    assert device.state is DeviceState.DISCONNECTED and device.plr is None
    assert "may still be open" in (device.last_error or {})["message"]


@pytest.mark.parametrize(
    "error",
    [
        type("BadStr", (Exception,), {"__str__": lambda self: 1 / 0})(),
        type("Evil\x1b[31m\u202eName" + "X" * 500, (Exception,), {})("boom"),
        RuntimeError("A\x00\u2028" * 100_000),
    ],
    ids=["str_raises", "hostile_class_name", "huge_text"],
)
async def test_whatever_a_back_end_raises_reaches_callers_bounded_and_printable(
    robot: PlrLiquidHandler, error: Exception
) -> None:
    async def failing(*args: Any, **kwargs: Any) -> None:
        raise error

    robot.plr.backend.pick_up_tips = failing
    with pytest.raises(DeviceError, match="outcome unknown") as caught:
        await robot.invoke("pick_up_tips", {"slot": "tips/1"})
    with pytest.raises(DeviceError, match="cannot confirm") as stopped:
        await robot.stop()
    for shown in (caught.value, stopped.value):
        assert shown.message.isprintable() and len(shown.message) < 600
    assert len(repr(caught.value.to_dict())) < 2000


def test_a_deck_reference_is_not_called_before_it_is_known_to_make_a_deck(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Whatever a reference names would otherwise run with labmux's rights - and print into an MCP stream."""
    for reference in ("builtins:print", "builtins:breakpoint", "os:getcwd"):
        with pytest.raises(ConfigurationError, match="is not a PyLabRobot deck"):
            make(deck=reference)
    assert capsys.readouterr() == ("", "")


def test_g3_what_connecting_does_is_published_before_anyone_connects() -> None:
    """Connecting initialises and moves the robot: describe_device says so before anyone connects."""
    effects = PlrLiquidHandler.connect_effects
    assert "initialises the robot" in effects and "moves" in effects
    assert make().descriptor().to_dict()["connect_effects"] == effects
