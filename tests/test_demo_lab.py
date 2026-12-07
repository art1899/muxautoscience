"""The demo laboratory and the example configurations.

``demo_lab.yaml`` is what ``labmux init`` writes, so it is what most people
see first.  These tests hold it to what it promises: it loads and builds
without a warning, it is commented and safe by default, and the tasks it is
meant for - a dilution series read on the plate reader, spin then weigh, a
PCR set-up, adjusting pH while stirring - can really be carried out on it end
to end, through the eleven tools, the way a model would.  The examples next
to it must load and build as well.

Each lab gets its own state directory and is closed at the end.  Tool
results are treated as open dictionaries: the tests assert the keys they
need, never an exact key set, because the core may add to them.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.resources
import itertools
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import Approver
from labmux import CallContext, Lab, Toolset
from labmux.config import build_lab, load_config
from labmux.model import Risk
from labmux.registry import Registry
from labmux.sim.base import SimClock
from labmux.tools import ToolResult

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "src" / "labmux" / "templates" / "demo_lab.yaml"
EXAMPLES = ROOT / "examples"
CONFIGS = [TEMPLATE, EXAMPLES / "demo_lab.yaml", EXAMPLES / "full_bench.yaml", EXAMPLES / "mixed_lab.yaml"]

#: Each scripted scenario must be over within this much real time: the waits of the simulated
#: instruments in it, at the file's time scale, add up to less.  That sum is taken from what the
#: simulation asks its clock for (see ``waits``), not from a stopwatch, which on a busy or a
#: coarse-timed computer (Windows timers tick every 15.6 ms) also counts how long the computer
#: took to get round to the scenario.
SCENARIO_BUDGET_S = 2.0
#: ... and the stopwatch only has to show that it was not run at the speed of real instruments
#: (minutes): a limit that no busy computer comes near.
SCENARIO_REAL_LIMIT_S = 30.0


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The real seconds each wait of a simulated instrument takes at its time scale, in order."""
    asked: list[float] = []
    sleep = SimClock.sleep

    async def counted(clock: SimClock, seconds: float) -> None:
        asked.append(max(0.0, seconds) / clock.speed)
        await sleep(clock, seconds)

    monkeypatch.setattr(SimClock, "sleep", counted)
    return asked


@contextlib.asynccontextmanager
async def started(
    path: Path,
    state: Path,
    *,
    time_scale: float | None = None,
    approval_valid_for_s: float | None = None,
) -> AsyncIterator[Lab]:
    """Build the lab of ``path`` with its own state directory, start it, and close it afterwards.

    :param time_scale: run faster than the file says - only for the longer
        tasks that are not among the brief's timed scenarios.
    :param approval_valid_for_s: an approval lasts this long instead of the file's hour.
    """
    config, _ = load_config(path)
    if time_scale is not None:
        config.simulation.time_scale = time_scale
    if approval_valid_for_s is not None:
        config.safety.approval_valid_for_s = approval_valid_for_s
    lab = build_lab(config, base_dir=state)
    async with lab:
        yield lab


def model_context(approver: Approver) -> CallContext:
    """A model whose approval requests are answered by a person at the bench."""
    return CallContext(actor="model", source="test", approver=approver, approver_trust="operator")


#: How many ``get_job`` calls a followed job may take (each waits at most the toolset's ``max_wait_s``):
#: only a guard against a job that never ends.
FOLLOW_CALLS = 12


async def ok(
    tools: Toolset, tool: str, args: dict[str, Any], ctx: CallContext, *, follow: bool = False
) -> dict[str, Any]:
    """Call a tool that must succeed and return its data.

    :param follow: if the tool returns a job that is still under way, follow it with ``get_job``
        until it is over, as a model follows a long operation, and judge the finished job.  For
        scenarios longer than a tool's wait: how fast the computer is then decides how many calls
        that takes, not the outcome.
    """
    result = await tools.call(tool, args, ctx)
    if follow:
        result = await to_its_end(tools, result, ctx)
    assert not result.is_error, result.data
    data: dict[str, Any] = result.data
    if "status" in data:
        assert data["status"] == "succeeded", data
    return data


async def to_its_end(tools: Toolset, result: ToolResult, ctx: CallContext) -> ToolResult:
    """A tool's answer about a job once the job is over, followed with ``get_job`` as a model follows it."""
    for _ in range(FOLLOW_CALLS):
        if result.data.get("finished", True):
            break
        result = await tools.call(
            "get_job", {"job_id": result.data["job_id"], "wait_s": tools.max_wait_s}, ctx
        )
    return result


async def run(tools: Toolset, device: str, command: str, ctx: CallContext, **params: Any) -> dict[str, Any]:
    """``execute_command`` that must succeed; returns the finished job."""
    return await ok(
        tools, "execute_command", {"device_id": device, "command": command, "params": params}, ctx
    )


async def read(tools: Toolset, device: str, *names: str) -> dict[str, Any]:
    """Property values by name, read through ``read_properties``."""
    data = await ok(tools, "read_properties", {"device_id": device, "properties": list(names)}, CallContext())
    return {name: entry["value"] for name, entry in data["properties"].items()}


#: The liquid handler's deck as its notes in demo_lab.yaml describe it.
DECK = (
    ("1", "tiprack_96_300ul"),
    ("2", "tiprack_96_20ul"),
    ("3", "tuberack_24_1500ul"),
    ("4", "plate_96_flat_360ul"),
    ("5", "plate_96_pcr_200ul"),
)


async def declare_the_deck(tools: Toolset, ctx: CallContext) -> None:
    """Declare every slot, as the notes tell a model to - and check that the notes say what is declared."""
    notes = (await ok(tools, "describe_device", {"device_id": "liquid_handler"}, ctx))["notes"]
    for slot, labware in DECK:
        assert f"Slot {slot}" in notes and labware in notes, (slot, labware)
        await run(tools, "liquid_handler", "load_labware", ctx, slot=slot, labware_type=labware)


# ------------------------------------------------------------------ the files


def test_the_example_is_a_byte_identical_copy_of_the_template() -> None:
    assert (EXAMPLES / "demo_lab.yaml").read_bytes() == TEMPLATE.read_bytes()


def test_the_template_ships_inside_the_package() -> None:
    shipped = importlib.resources.files("labmux.templates").joinpath("demo_lab.yaml")
    assert shipped.read_bytes() == TEMPLATE.read_bytes()
    import labmux.templates

    assert labmux.templates.__doc__


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.name if p.parent == EXAMPLES else "template")
async def test_every_configuration_loads_builds_and_starts(path: Path, tmp_path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.isascii()
    config, _ = load_config(path)
    assert config.devices
    async with started(path, tmp_path) as lab:
        # A shared transport whose devices are all simulated is not built (nothing would use it),
        # and the lab says so; nothing else may be warned about.
        assert [w for w in lab.warnings if not w.startswith("shared transports not built")] == []
        assert set(lab.devices) == set(config.devices)
        status = lab.status()
        for device_id, device in status["devices"].items():
            assert device["state"] == "idle", device_id
        assert lab.simulated
    # The state stayed where it was put.
    assert (tmp_path / (config.state_dir or ".labmux")).is_dir()


def test_the_full_bench_has_every_simulated_instrument_once() -> None:
    config, _ = load_config(EXAMPLES / "full_bench.yaml")
    drivers = [device.driver for device in config.devices.values()]
    simulated = sorted(name for name in Registry().names("drivers") if name.startswith("sim."))
    assert sorted(drivers) == simulated


def test_the_mixed_lab_shows_what_a_real_configuration_has() -> None:
    config, _ = load_config(EXAMPLES / "mixed_lab.yaml")
    registry = Registry()
    real = {i: d for i, d in config.devices.items() if not d.driver.startswith("sim.")}
    assert len({d.driver for d in real.values()}) >= 3
    for device_id, device in real.items():
        assert device.driver in registry.names("drivers"), device_id
        assert device.simulate, f"{device_id} must load anywhere"
        assert device.identity, f"{device_id} should pin its identity"
        assert device.transport is not None, device_id
        section = (
            device.transport if isinstance(device.transport, dict) else config.transports[device.transport]
        )
        assert section["type"] in ("serial", "tcp")
    assert any(isinstance(d.transport, str) for d in real.values()), "a shared transport"
    assert sum(isinstance(d.transport, str) for d in real.values()) >= 2
    assert any(d.limits for d in real.values())
    assert any(d.driver.startswith("sim.") for d in config.devices.values())
    assert config.safety.allow and all(a.reason and a.expires for a in config.safety.allow)
    # The standing approvals cover what they say while they last (a fixed date, not today's).
    before, after = datetime(2027, 1, 1, tzinfo=UTC), datetime(2028, 1, 1, tzinfo=UTC)
    assert config.safety.standing_approval("balance", "tare", Risk.LOW, {}, now=before) is not None
    assert config.safety.standing_approval("balance", "tare", Risk.LOW, {}, now=after) is None
    assert config.safety.standing_approval("stirrer", "start_stirring", Risk.LOW, {}, now=before) is None
    (interlock,) = config.safety.interlocks
    assert interlock.when.device != interlock.require.device


# -------------------------------------------------------- the demo's promises


def test_the_demo_is_a_small_commented_bench_that_is_safe_by_default() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    config, _ = load_config(TEMPLATE)
    assert 8 <= len(config.devices) <= 14
    for device_id, device in config.devices.items():
        assert device.driver.startswith("sim."), device_id
        assert device.name and len(device.notes) > 40, device_id
        assert not device.enable, "nothing opt-in in the demo"
    # Every top-level section is introduced by a comment.
    lines = text.splitlines()
    for n, line in enumerate(lines):
        if line and not line.startswith((" ", "#")) and not line.startswith("labmux:"):
            assert lines[n - 1].startswith("#"), f"section {line!r} has no comment"
    # The default approval policy, and standing approvals that are few, named and bounded.
    assert config.safety.confirm_at == Risk.MODERATE
    assert config.safety.confirm_simulated
    assert 1 <= len(config.safety.allow) <= 2
    for approval in config.safety.allow:
        assert "*" not in approval.device + approval.command
        assert approval.max_risk <= Risk.MODERATE
        assert approval.reason
    # Fast enough to be pleasant: ten simulated minutes in seconds.
    assert 600 / config.simulation.time_scale <= 10
    assert config.simulation.seed is not None


async def test_nothing_on_the_demo_bench_heats_into_high_risk(tmp_path: Path) -> None:
    async with started(TEMPLATE, tmp_path) as lab:
        tools = Toolset(lab)
        ctx = CallContext()
        for device in lab.devices.values():
            spec = device.commands.get("set_temperature")
            if spec is None:
                continue
            top = spec.params["properties"]["temperature_c"]["maximum"]
            check = await tools.call(
                "execute_command",
                {
                    "device_id": device.id,
                    "command": "set_temperature",
                    "params": {"temperature_c": top},
                    "dry_run": True,
                },
                ctx,
            )
            assert not check.is_error, check.data
            assert check.data["risk"] in ("low", "moderate"), (device.id, check.data)


#: What the comment on ``confirm_at`` in demo_lab.yaml says runs at once, and what waits for a yes.
RUNS_AT_ONCE = [
    ("plate_reader", "read_absorbance", {"wavelengths_nm": [450]}),
    ("balance", "read_weight", {}),
    ("centrifuge", "open_door", {}),
    ("heater_shaker", "start_shaking", {"speed_rpm": 800}),
    ("heater_shaker", "start_shaking", {"speed_rpm": 2000}),
    ("hotplate", "start_stirring", {"speed_rpm": 300}),
    ("hotplate", "start_stirring", {"speed_rpm": 1500}),
    ("heater_shaker", "set_temperature", {"temperature_c": 60}),
    ("hotplate", "set_temperature", {"temperature_c": 60}),
]
WAITS_FOR_A_YES = [
    ("heater_shaker", "start_shaking", {"speed_rpm": 2001}),
    ("liquid_handler", "pick_up_tips", {"slot": "1"}),
    ("centrifuge", "spin", {"duration_s": 60, "rcf_xg": 1000}),
    ("plate_sealer", "seal_plate", {}),
    (
        "thermocycler",
        "run_profile",
        {"stages": [{"steps": [{"temperature_c": 95, "hold_s": 10}], "repeat_count": 1}]},
    ),
    ("titrant_pump", "withdraw", {"volume_ml": 0.1, "flow_rate_ml_min": 1}),
    ("ph_meter", "calibrate_ph", {"buffer_ph": 7.0}),
    ("incubator", "set_temperature", {"temperature_c": 37}),
    ("heater_shaker", "set_temperature", {"temperature_c": 65}),
    ("hotplate", "set_temperature", {"temperature_c": 61}),
]


async def test_the_comment_on_confirm_at_says_what_the_demo_does(tmp_path: Path) -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "stirring, shaking up to\n  # 2000 rpm and heating up to 60 degC run at once" in text
    assert "faster\n  # shaking and anything hotter wait for a yes" in text
    async with started(TEMPLATE, tmp_path) as lab:
        tools = Toolset(lab)
        ctx = CallContext()
        await declare_the_deck(tools, ctx)  # a dry run still checks the deck
        for expected, cases in ((False, RUNS_AT_ONCE), (True, WAITS_FOR_A_YES)):
            for device, command, params in cases:
                args = {"device_id": device, "command": command, "params": params, "dry_run": True}
                check = await ok(tools, "execute_command", args, ctx)
                assert check["needs_approval"] is expected, (device, command, check)


async def _plate_readings(path: Path, state: Path) -> Any:
    async with started(path, state) as lab:
        tools = Toolset(lab, default_wait_s=5)
        ctx = CallContext()
        job = await run(
            tools, "plate_reader", "read_absorbance", ctx, wavelengths_nm=[450, 600], wells=["A1", "H12"]
        )
        fluorescence = await run(
            tools, "plate_reader", "read_fluorescence", ctx, excitation_nm=485, emission_nm=535, wells=["B2"]
        )
        return job["result"], fluorescence["result"]


async def test_the_demo_seed_gives_the_same_plate_readings_on_every_run(tmp_path: Path) -> None:
    first = await _plate_readings(TEMPLATE, tmp_path / "one")
    assert first == await _plate_readings(TEMPLATE, tmp_path / "two")


# ------------------------------------------------- scenario 1: dilution, read


async def test_a_dilution_series_read_on_the_plate_reader(tmp_path: Path, waits: list[float]) -> None:
    approver = Approver(True)
    ctx = model_context(approver)
    async with started(TEMPLATE, tmp_path) as lab:
        tools = Toolset(lab, default_wait_s=5, max_wait_s=10)
        started_at = asyncio.get_running_loop().time()

        listing = await ok(tools, "list_devices", {}, ctx)
        ids = [device["id"] for device in listing["devices"]]
        assert {"liquid_handler", "plate_reader"} <= set(ids)
        handler = await ok(tools, "describe_device", {"device_id": "liquid_handler"}, ctx)
        assert "transfer" in handler["commands"]

        # Tell the robot what is on its deck, every slot, as the notes say.
        await declare_the_deck(tools, ctx)

        # A two-fold series in A1 to A5: buffer into A2-A5, stock into A1, then 100 uL along the row.
        row = [f"A{n}" for n in range(1, 6)]
        steps = [
            {
                "device": "liquid_handler",
                "command": "transfer",
                "params": {
                    "source_slot": "3",
                    "source_wells": ["A2"] * 4,
                    "dest_slot": "4",
                    "dest_wells": row[1:],
                    "volume_ul": 100,
                    "new_tip": "once",
                },
                "label": "buffer",
            },
            {
                "device": "liquid_handler",
                "command": "transfer",
                "params": {
                    "source_slot": "3",
                    "source_wells": ["A1"],
                    "dest_slot": "4",
                    "dest_wells": ["A1"],
                    "volume_ul": 200,
                },
                "label": "stock",
            },
            {
                "device": "liquid_handler",
                "command": "transfer",
                "params": {
                    "source_slot": "4",
                    "source_wells": row[:-1],
                    "dest_slot": "4",
                    "dest_wells": row[1:],
                    "volume_ul": 100,
                    "mix_after_count": 2,
                },
                "label": "series",
            },
        ]
        plan = await ok(
            tools, "run_protocol", {"name": "Dilution series, row A", "steps": steps, "dry_run": True}, ctx
        )
        assert plan["valid"] is True
        assert plan["needs_approval"] is False  # the demo's one standing approval covers transfers
        # About a second on a fast computer, but it waits on its timers dozens of times: with timers
        # that fire 50 ms late it takes some 4 s, close to the tool's 5 s wait.  So it is followed to
        # its end; SCENARIO_REAL_LIMIT_S and SCENARIO_BUDGET_S still bound it.
        args = {"name": "Dilution series, row A", "steps": steps}
        done = await ok(tools, "run_protocol", args, ctx, follow=True)
        assert done["status"] == "succeeded"
        assert approver.requests == []

        # A person carries the plate to the reader's drawer.
        await run(tools, "plate_reader", "open_door", ctx)
        await run(tools, "plate_reader", "close_door", ctx)
        job = await run(tools, "plate_reader", "read_absorbance", ctx, wavelengths_nm=[450, 600], wells=row)

        readings = job["result"]["readings"]
        assert [r["wavelength_nm"] for r in readings] == [450, 600]
        for reading in readings:
            assert list(reading["absorbance_au"]) == row
            assert all(isinstance(v, float) for v in reading["absorbance_au"].values())
        at_450 = [readings[0]["absorbance_au"][well] for well in row]
        assert all(a > b for a, b in itertools.pairwise(at_450)), at_450
        assert at_450[0] > readings[1]["absorbance_au"]["A1"]  # the dye absorbs at 450, not at 600
        assert asyncio.get_running_loop().time() - started_at < SCENARIO_REAL_LIMIT_S
        assert waits and sum(waits) < SCENARIO_BUDGET_S, sum(waits)


# -------------------------------------------- scenario 2: refused, fixed, done


async def test_a_spin_with_the_lid_open_is_refused_then_fixed_then_weighed(
    tmp_path: Path, waits: list[float]
) -> None:
    approver = Approver(True)
    ctx = model_context(approver)
    async with started(TEMPLATE, tmp_path) as lab:
        tools = Toolset(lab, default_wait_s=5, max_wait_s=10)
        started_at = asyncio.get_running_loop().time()

        await run(tools, "centrifuge", "open_door", ctx)  # a person loads two tubes
        spin = {"device_id": "centrifuge", "command": "spin", "params": {"duration_s": 30, "rcf_xg": 2000}}
        refused = await tools.call("execute_command", spin, ctx)
        assert refused.is_error
        error = refused.data["error"]
        assert error["code"] == "interlock"
        assert "lid" in error["message"]
        assert "close_door" in error["hint"]
        assert approver.requests == [], "an interlock refuses before anyone is asked"

        # The model follows the hint.
        await run(tools, "centrifuge", "close_door", ctx)
        first = await tools.call("execute_command", {**spin, "wait_s": 0.1}, ctx)
        assert not first.is_error, first.data
        assert len(approver.requests) == 1  # spinning is moderate risk: a person said yes
        job_id = first.data["job_id"]

        # The reverse interlock: the lid stays shut while the rotor turns.
        assert first.data["status"] == "running", first.data
        early = await tools.call("execute_command", {"device_id": "centrifuge", "command": "open_door"}, ctx)
        assert early.is_error and early.data["error"]["code"] == "interlock"
        assert "rotor_at_rest" in early.data["error"]["hint"]
        finished = await ok(tools, "get_job", {"job_id": job_id, "wait_s": 5}, ctx)
        assert finished["status"] == "succeeded"
        waited = await ok(
            tools,
            "wait",
            {
                "seconds": 120,
                "until": {"device_id": "centrifuge", "property": "rotor_at_rest", "op": "==", "value": True},
            },
            ctx,
        )
        assert waited["condition_met"] is True
        await run(tools, "centrifuge", "open_door", ctx)

        # Then weigh. Nothing in the simulation loads the pan, and the notes tell the model so.
        empty = await run(tools, "balance", "read_weight", ctx)
        assert empty["result"]["weight_g"] == pytest.approx(0.0, abs=0.0003)
        notes = (await ok(tools, "describe_device", {"device_id": "balance"}, ctx))["notes"]
        assert "reads 0 g" in notes
        # Here the test plays the person: tare with the empty tube, then the filled tube on the pan.
        balance = lab.device("balance")
        balance.sim_pan_load_g = 1.0  # type: ignore[attr-defined]
        await run(tools, "balance", "tare", ctx)
        balance.sim_pan_load_g = 1.0 + 0.2513  # type: ignore[attr-defined]
        weighed = await run(tools, "balance", "read_weight", ctx)
        assert weighed["result"]["weight_g"] == pytest.approx(0.2513, abs=0.0005)
        assert weighed["result"]["is_stable"] is True
        assert len(approver.requests) == 1
        assert asyncio.get_running_loop().time() - started_at < SCENARIO_REAL_LIMIT_S
        assert waits and sum(waits) < SCENARIO_BUDGET_S, sum(waits)


# ------------------------------------------------- scenario 3: emergency stop


async def test_an_emergency_stop_in_the_middle_of_a_long_step(tmp_path: Path, waits: list[float]) -> None:
    approver = Approver(True)
    ctx = model_context(approver)
    async with started(TEMPLATE, tmp_path) as lab:
        tools = Toolset(lab, default_wait_s=5, max_wait_s=10)
        started_at = asyncio.get_running_loop().time()

        await run(tools, "heater_shaker", "set_temperature", ctx, temperature_c=37)
        await run(tools, "heater_shaker", "lock_plate", ctx)
        long = await tools.call(
            "execute_command",
            {
                "device_id": "heater_shaker",
                "command": "start_shaking",
                "params": {"speed_rpm": 800, "duration_s": 3600},
                "wait_s": 0.2,
            },
            ctx,
        )
        assert not long.is_error and long.data["status"] == "running", long.data
        await run(tools, "hotplate", "start_stirring", ctx, speed_rpm=300)

        stopped = await ok(
            tools, "emergency_stop", {"reason": "liquid on the bench"}, CallContext(actor="model")
        )
        assert stopped["emergency_stop"]["engaged"] is True

        job = await tools.call("get_job", {"job_id": long.data["job_id"], "wait_s": 2}, ctx)
        assert job.data["finished"] is True
        assert job.data["status"] in ("cancelled", "failed")
        shaker = await read(tools, "heater_shaker", "shaking_speed_rpm", "target_temperature_c")
        assert shaker["target_temperature_c"] is None
        waited = await ok(
            tools,
            "wait",
            {
                "seconds": 30,
                "until": {
                    "device_id": "heater_shaker",
                    "property": "shaking_speed_rpm",
                    "op": "==",
                    "value": 0,
                },
            },
            ctx,
        )
        assert waited["condition_met"] is True
        assert (await read(tools, "hotplate", "stirring_speed_rpm"))["stirring_speed_rpm"] == 0

        # Everything that acts is refused, and the model is told who can undo it.
        for device, command, params in (
            ("heater_shaker", "set_temperature", {"temperature_c": 30}),
            ("plate_reader", "open_door", {}),
        ):
            refused = await tools.call(
                "execute_command", {"device_id": device, "command": command, "params": params}, ctx
            )
            assert refused.is_error
            assert refused.data["error"]["code"] == "emergency_stop_active"
            assert "operator" in refused.data["error"]["hint"]
        status = await ok(tools, "get_lab_status", {}, ctx)
        assert status["emergency_stop"]["engaged"] is True
        assert approver.requests == []

        # Only a person resets it - not through the tools - and then work resumes.
        await lab.reset_emergency_stop(operator="pat", note="bench wiped, shaker checked")
        await run(tools, "plate_reader", "open_door", ctx)
        assert asyncio.get_running_loop().time() - started_at < SCENARIO_REAL_LIMIT_S
        assert waits and sum(waits) < SCENARIO_BUDGET_S, sum(waits)


@pytest.mark.parametrize("path", [TEMPLATE, EXAMPLES / "full_bench.yaml"], ids=lambda p: p.name)
async def test_d6_the_culture_incubator_starts_as_its_notes_say(path: Path, tmp_path: Path) -> None:
    """Cultures inside: at 37 degC and 5 % CO2 when the lab starts, not switched off at room conditions."""
    async with started(path, tmp_path) as lab:
        values = await read(
            Toolset(lab), "incubator", "temperature_c", "target_temperature_c", "co2_pct", "target_co2_pct"
        )
    assert values["target_temperature_c"] == 37 and values["target_co2_pct"] == 5
    assert values["temperature_c"] == pytest.approx(37, abs=0.5)
    assert values["co2_pct"] == pytest.approx(5, abs=0.3)


async def test_d6_an_incubator_without_initial_setpoints_starts_switched_off() -> None:
    from labmux.sim.instruments import SimIncubator

    incubator = SimIncubator("inc", options={"seed": 1})
    await incubator.connect()
    assert await incubator.read("target_temperature_c") is None
    assert await incubator.read("target_co2_pct") is None
    assert await incubator.read("temperature_c") == pytest.approx(22, abs=0.5)


def test_the_notes_say_where_the_simulation_does_not_carry_samples_over() -> None:
    # A model that pipettes, pumps or weighs and then waits for the reader, the pH meter or the
    # balance to show it would wait for ever: the notes of those three say so, in the same words.
    config, _ = load_config(TEMPLATE)
    sentence = "The simulated instruments do not share samples"
    for device_id in ("plate_reader", "ph_meter", "balance"):
        assert sentence in " ".join(config.devices[device_id].notes.split()), device_id
    handler = " ".join(config.devices["liquid_handler"].notes.split())
    assert "smallest tips that hold the volume" in handler


# ---------------------------------------------- the other tasks of the demo


#: The wells of the PCR plate that the PCR set-up fills.
PCR_WELLS = [f"A{n}" for n in range(1, 7)]


def pcr_set_up() -> list[Any]:
    """The pipetting plan of a PCR set-up: 21 steps, seven 20 uL tips of slot 2, 20 uL in each well.

    15 uL of master mix, then 5 uL of each template: small volumes for the 20 uL tips of slot 2.
    One tip for the master mix across the row, the way the notes give for tips of one's choice -
    pick up, transfer with that tip, drop - all in one plan.
    """

    def with_a_small_tip(source: list[str], dest: list[str], volume_ul: float, **more: Any) -> list[Any]:
        return [
            {"device": "liquid_handler", "command": "pick_up_tips", "params": {"slot": "2"}},
            {
                "device": "liquid_handler",
                "command": "transfer",
                "params": {
                    "source_slot": "3",
                    "source_wells": source,
                    "dest_slot": "5",
                    "dest_wells": dest,
                    "volume_ul": volume_ul,
                    "new_tip": "never",
                    **more,
                },
            },
            {"device": "liquid_handler", "command": "drop_tips", "params": {}},
        ]

    steps = with_a_small_tip(["B1"], PCR_WELLS, 15)
    for n, well in enumerate(PCR_WELLS, start=1):
        steps += with_a_small_tip([f"C{n}"], [well], 5, mix_after_count=2)
    return steps


async def test_a_pcr_set_up_from_pipetting_to_cycling(tmp_path: Path) -> None:
    approver = Approver(True)
    ctx = model_context(approver)
    # At the file's own time scale (100).  An approval lasts an hour of the lab's time, and the lab
    # counts every real second of the plan - the computer's own delays included - as time_scale
    # seconds: at 1000, 3.6 real seconds.  The pipetting plan below needs about 105 simulated
    # seconds, but it waits on its timers about a hundred times; a computer whose timers fire up to
    # 50 ms late (Windows ticks every 15.6 ms; a busy runner adds more) spends 5 real seconds more on
    # it - at 100 that is 9 simulated minutes, at 1000 more than the hour.  Sealing from cold and the
    # cycling take minutes of simulated time, longer than a tool's wait: each job is followed
    # with get_job to its end, as a model follows a long operation.  About 9 s in all.
    async with started(TEMPLATE, tmp_path) as lab:
        assert lab.time_scale == 100
        tools = Toolset(lab, default_wait_s=5, max_wait_s=10)

        async def to_the_end(device: str, command: str, **params: Any) -> dict[str, Any]:
            args = {"device_id": device, "command": command, "params": params}
            return await ok(tools, "execute_command", args, ctx, follow=True)

        await declare_the_deck(tools, ctx)
        wells = PCR_WELLS
        await ok(
            tools, "run_protocol", {"name": "PCR set-up, row A", "steps": pcr_set_up()}, ctx, follow=True
        )
        assert len(approver.requests) == 1  # one plan, one yes (tip handling is not pre-approved)
        handler = lab.device("liquid_handler")
        assert set(handler.sim_pipette_tips_used) == {"2"}  # type: ignore[attr-defined]
        assert len(handler.sim_pipette_tips_used["2"]) == 7  # type: ignore[attr-defined]
        assert handler.sim_pipette_well_change_ul["5"] == pytest.approx(  # type: ignore[attr-defined]
            dict.fromkeys(wells, 20.0)
        )

        await to_the_end("plate_sealer", "seal_plate")
        assert len(approver.requests) == 2

        await to_the_end("thermocycler", "open_door")
        await to_the_end("thermocycler", "close_door")
        profile = [
            {"steps": [{"temperature_c": 95, "hold_s": 60}], "repeat_count": 1},
            {
                "steps": [
                    {"temperature_c": 95, "hold_s": 15},
                    {"temperature_c": 58, "hold_s": 30},
                    {"temperature_c": 72, "hold_s": 30},
                ],
                "repeat_count": 3,
            },
            {"steps": [{"temperature_c": 72, "hold_s": 120}], "repeat_count": 1},
        ]
        await to_the_end("thermocycler", "run_profile", stages=profile, sample_volume_ul=20)
        assert len(approver.requests) == 3
        after = await read(tools, "thermocycler", "profile_stage_index", "door_state")
        assert after["profile_stage_index"] is None
        await to_the_end("thermocycler", "open_door")


async def test_a_pcr_set_up_whose_approval_is_used_up_half_way_is_not_carried_on(tmp_path: Path) -> None:
    """The plan's one approval lasts 20 s of the lab's time here, and its pipetting alone takes some
    105 s by the simulated instruments' own clocks.  So the approval is used up part of the way
    through, however fast or slow the computer (a slow one only uses it up sooner): the plan stops
    at the next step that needs it, and is not carried on - or asked again - on the strength of a
    stale yes."""
    approver = Approver(True)
    ctx = model_context(approver)
    async with started(TEMPLATE, tmp_path, approval_valid_for_s=20) as lab:
        tools = Toolset(lab, default_wait_s=5, max_wait_s=10)
        await declare_the_deck(tools, ctx)
        steps = pcr_set_up()
        result = await tools.call("run_protocol", {"name": "PCR set-up, row A", "steps": steps}, ctx)
        result = await to_its_end(tools, result, ctx)
        job = result.data
        assert result.is_error and job["status"] == "denied", job
        assert "an approval is valid for 20 s" in job["error"]["message"], job["error"]
        assert len(approver.requests) == 1
        # Under way when it went stale - at least the first tip was used - and stopped well short of
        # the seventh: what ran stands, nothing after it ran.
        statuses = [step["status"] for step in job["steps"]]
        assert statuses[0] == "succeeded" and statuses[-1] == "not_run", statuses
        handler = lab.device("liquid_handler")
        used = len(handler.sim_pipette_tips_used.get("2", set()))  # type: ignore[attr-defined]
        assert 1 <= used < 7, used
        filled = handler.sim_pipette_well_change_ul.get("5", {})  # type: ignore[attr-defined]
        assert filled != pytest.approx(dict.fromkeys(PCR_WELLS, 20.0))


async def test_adjusting_ph_while_stirring(tmp_path: Path) -> None:
    approver = Approver(True)
    ctx = model_context(approver)
    async with started(TEMPLATE, tmp_path) as lab:
        tools = Toolset(lab, default_wait_s=5, max_wait_s=10)
        await run(tools, "hotplate", "start_stirring", ctx, speed_rpm=300)
        assert (await read(tools, "hotplate", "stirring_speed_rpm"))["stirring_speed_rpm"] > 0

        # Two-point calibration; each point asks a person to put the electrode into the buffer.
        await run(tools, "ph_meter", "calibrate_ph", ctx, buffer_ph=7.0, point_index=1)
        await run(tools, "ph_meter", "calibrate_ph", ctx, buffer_ph=4.01, point_index=2)
        assert len(approver.requests) == 2
        before = (await run(tools, "ph_meter", "read_ph", ctx))["result"]
        # The notes say the electrode is back in the beaker: the reading is the beaker's, not the buffer's.
        beaker = lab.device("ph_meter").sim_ph_liquid  # type: ignore[attr-defined]
        assert abs(beaker - 4.01) > 1
        assert before["ph"] == pytest.approx(beaker, abs=0.02)

        # One addition of titrant as one plan: a single approval for the four steps.
        steps = [
            {"device": "titrant_pump", "command": "set_valve_position", "params": {"position": "reservoir"}},
            {
                "device": "titrant_pump",
                "command": "withdraw",
                "params": {"volume_ml": 1.0, "flow_rate_ml_min": 10},
            },
            {"device": "titrant_pump", "command": "set_valve_position", "params": {"position": "line_1"}},
            {
                "device": "titrant_pump",
                "command": "infuse",
                "params": {"volume_ml": 0.2, "flow_rate_ml_min": 2},
            },
            {"read": {"device": "ph_meter", "properties": ["ph"]}},
        ]
        await ok(tools, "run_protocol", {"name": "Add 0.2 mL NaOH", "steps": steps}, ctx)
        assert len(approver.requests) == 3
        pump = await read(tools, "titrant_pump", "syringe_contents_ml", "valve_position")
        assert pump["syringe_contents_ml"] == pytest.approx(0.8, abs=1e-6)
        assert pump["valve_position"] == "line_1"
        after = (await run(tools, "ph_meter", "read_ph", ctx))["result"]
        for reading in (before, after):
            assert 0 <= reading["ph"] <= 14
            assert reading["is_stable"] is True
            assert reading["calibration_valid"] is True


async def test_the_mixed_lab_interlock_holds_before_anyone_is_asked(tmp_path: Path) -> None:
    approver = Approver(True)
    ctx = model_context(approver)
    async with started(EXAMPLES / "mixed_lab.yaml", tmp_path) as lab:
        tools = Toolset(lab, default_wait_s=2, max_wait_s=5)
        # Both pumps feed the titration beaker, and neither may add to it unstirred.
        for pump in ("titrant_pump", "acid_pump"):
            refused = await tools.call(
                "execute_command",
                {
                    "device_id": pump,
                    "command": "infuse",
                    "params": {"volume_ml": 0.5, "flow_rate_ml_min": 2},
                },
                ctx,
            )
            assert refused.is_error, pump
            assert refused.data["error"]["code"] == "interlock"
            assert "stirred" in refused.data["error"]["message"]
        assert approver.requests == []
        # Experimental drivers are supervised on real hardware only: in this file every real
        # driver is simulated, so a low-risk command on one of them asks nobody.
        check = await ok(
            tools,
            "execute_command",
            {
                "device_id": "stirrer",
                "command": "start_stirring",
                "params": {"speed_rpm": 300},
                "dry_run": True,
            },
            ctx,
        )
        assert check["needs_approval"] is False
