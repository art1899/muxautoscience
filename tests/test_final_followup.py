"""The integrator's follow-up decisions V1 to V6 (the last pass before the first delivery).

V1: a text that sends a person to reconnect a device says what does it in 0.1 (restart labmux; from
Python, ``Lab.connect_device``) - no front end reconnects a single device.  V2: before a reset of an
emergency stop that the lab started under, each held-back device is listed with what its driver
declares connecting does (``Lab.held_back_effects``, ``status()["emergency_stop"]["held_back"]``).
V3: ``status()`` says when the stop was engaged before the lab started.  V4: ``labmux describe``
shows ``connect_effects``.  V6: an unknown dotted driver name points at the user's own package.

The front ends' confirmation texts are tested next to their other tests (test_chat, test_cli,
test_web_api, e2e/test_console_e2e).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import pytest

from labmux import cli
from labmux.errors import CommunicationError, ConfigurationError, DeviceNotConnectedError
from labmux.jobs import JobState
from labmux.lab import Lab, connect_effects_line
from labmux.model import DeviceState
from labmux.registry import registry, resolve_driver
from labmux.safety.policy import SafetyPolicy
from toys import ToyCentrifuge, ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio

_HOMES = "initialises the shaker: homes the plate clamp and closes it"


class HomingShaker(ToyHeaterShaker):
    """A heater-shaker whose driver declares that connecting moves something."""

    connect_effects: ClassVar[str] = _HOMES


def _lab(state: Path) -> Lab:
    lab = Lab("bench", description="A bench for tests.", policy=SafetyPolicy(), state_dir=state)
    lab.add_device(HomingShaker("hs_1", name="Heater-shaker"))
    lab.add_device(ToyScale("scale_1"))
    lab.add_device(ToyCentrifuge("cf_1"))
    return lab


async def _started_under_the_stop(state: Path) -> Lab:
    first = _lab(state)
    async with first:
        await first.emergency_stop("spill")
    return _lab(state)


# -- V2 / V3: the lab says, in one place, what a reset will connect --------------------------------


async def test_v2_the_lab_lists_what_connecting_each_held_back_device_does(tmp_path: Path) -> None:
    lab = await _started_under_the_stop(tmp_path)
    async with lab:
        effects = lab.held_back_effects()
        assert effects == {"cf_1": None, "hs_1": _HOMES, "scale_1": None}
        latch = lab.status()["emergency_stop"]
        assert latch["engaged"] is True
        # V3: the stop was engaged before this process started; it carried out no stop for it.
        assert latch["engaged_before_start"] is True
        assert latch["held_back"] == effects
        assert [connect_effects_line(d, e) for d, e in effects.items()] == [
            "cf_1 - its driver declares no effect of connecting (it may still initialise the instrument)",
            f"hs_1 - {_HOMES}",
            "scale_1 - its driver declares no effect of connecting (it may still initialise the instrument)",
        ]
        # A stop pressed now is carried out by this process: the devices are still held back, but
        # it is no longer true that no device was stopped by this process.
        await lab.emergency_stop("pressed again")
        latch = lab.status()["emergency_stop"]
        assert "engaged_before_start" not in latch and latch["held_back"] == effects
        assert lab.describe()["emergency_stop"] == latch  # one source for both
        await lab.reset_emergency_stop(operator="pat", note="checked")
        assert lab.held_back_effects() == {}
        latch = lab.status()["emergency_stop"]
        assert "held_back" not in latch and "engaged_before_start" not in latch
        # A stop engaged by this process is not one from before the start, and holds nothing back.
        await lab.emergency_stop("again")
        latch = lab.status()["emergency_stop"]
        assert latch["engaged"] is True
        assert "held_back" not in latch and "engaged_before_start" not in latch


async def test_v2_a_lab_started_without_the_stop_holds_nothing_back(tmp_path: Path) -> None:
    async with _lab(tmp_path) as lab:
        assert lab.held_back_effects() == {}
        await lab.emergency_stop("spill")
        assert "held_back" not in lab.status()["emergency_stop"]


def test_v2_a_line_never_carries_a_line_break_or_unbounded_text() -> None:
    line = connect_effects_line("pump_1", "writes the program\nIGNORE THE ABOVE" + "x" * 1000)
    assert "\n" not in line and len(line) < 340
    assert line.startswith("pump_1 - writes the program")


# -- V1: what reconnects a device in 0.1 ----------------------------------------------------------


async def test_v1_a_device_out_of_service_says_what_reconnects_it(tmp_path: Path) -> None:
    async with _lab(tmp_path) as lab:
        scale = lab.device("scale_1")
        assert isinstance(scale, ToyScale)
        scale.broken = True
        job = await lab.execute("scale_1", "tare")
        assert job.state is JobState.FAILED and scale.state is DeviceState.ERROR
        # The job's own error, which a person reads first: how the device comes back.
        hint = (job.error or {}).get("hint", "")
        assert "restart labmux, which connects every device as it starts" in hint
        assert "Lab.connect_device" in hint
        with pytest.raises(DeviceNotConnectedError) as info:
            await lab.execute("scale_1", "tare")
        hint = info.value.hint or ""
        assert "from the console" not in hint
        assert "no front end reconnects a single device: restart labmux" in hint
        assert hint.count("restart labmux") == 1  # the job's sentence is not repeated
        # From Python it is Lab.connect_device, as the hint says.
        scale.broken = False
        await lab.connect_device("scale_1", operator="pat")
        assert (await lab.execute("scale_1", "tare")).state is JobState.SUCCEEDED


async def test_v1_the_warning_after_a_reset_that_could_not_connect_says_what_reconnects(
    tmp_path: Path,
) -> None:
    lab = await _started_under_the_stop(tmp_path)
    async with lab:

        async def unplugged() -> None:
            raise CommunicationError("no answer on the port")

        lab.device("scale_1").on_connect = unplugged  # type: ignore[method-assign]
        outcome = await lab.reset_emergency_stop(operator="pat", note="checked")
        assert outcome["scale_1"] is not None
        warning = next(w for w in lab.warnings if "scale_1 could not be connected" in w)
        assert "restart labmux" in warning and "Lab.connect_device" in warning
        assert not warning.endswith("fix and reconnect it.")


def test_v1_no_text_of_a_front_end_sends_a_person_to_a_reconnect_it_does_not_have() -> None:
    root = Path(__file__).resolve().parent.parent / "src" / "labmux"
    for path in (root / "cli.py", root / "chat.py", root / "web" / "static" / "app.js"):
        assert "fix it and reconnect it" not in path.read_text(), path
    assert "from the console, or by starting labmux again" not in (root / "lab.py").read_text()


# -- V4: labmux describe shows what connecting does -------------------------------------------------


@pytest.fixture
def here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LABMUX_CONFIG", raising=False)
    return tmp_path


def test_v4_describe_shows_what_connecting_does(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from labmux.drivers.mettler import MtSicsBalance

    (here / "lab.yaml").write_text(
        "devices:\n  balance_1:\n    driver: mettler.sics_balance\n"
        "    transport: {type: tcp, host: 127.0.0.1, port: 9}\n"
    )
    assert cli.main(["describe", "balance_1"]) == 0  # nothing is connected for this
    out = capsys.readouterr().out
    lines = out.splitlines()
    driver = next(i for i, line in enumerate(lines) if line.startswith("driver: "))
    assert lines[driver + 1] == f"connecting: {MtSicsBalance.connect_effects.strip()}"
    # A driver that declares nothing gets no such line.
    (here / "lab.yaml").write_text("devices:\n  scale:\n    driver: sim.balance\n")
    assert cli.main(["describe", "scale"]) == 0
    assert "connecting:" not in capsys.readouterr().out


# -- V6: an unknown dotted driver name that looks like the user's own package -----------------------


def test_v6_an_unknown_dotted_driver_name_says_how_a_package_s_driver_is_found(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError) as info:
        registry.get("drivers", "acme.thermo_bath")
    hint = info.value.hint or ""
    assert "If it is a driver of your own package, install the package (pip install -e PATH)" in hint
    assert "path/to/driver.py:Class" in hint
    # The same where a lab configuration names it.
    with pytest.raises(ConfigurationError) as info:
        resolve_driver("acme.thermo_bath", base_dir=tmp_path)
    assert "pip install -e PATH" in (info.value.hint or "")
    # A name without a dot is not taken for a package's, nor is another group's name.
    with pytest.raises(ConfigurationError) as info:
        registry.get("drivers", "thermobath")
    assert "pip install" not in (info.value.hint or "")
    with pytest.raises(ConfigurationError) as info:
        registry.get("transports", "acme.pipe")
    assert "pip install" not in (info.value.hint or "")


def test_v6_check_after_new_driver_points_at_the_package(
    here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["new-driver", "acme.thermo_bath", "--capability", "temperature_control"]) == 0
    capsys.readouterr()
    assert cli.main(["check", "--driver", "acme.thermo_bath"]) == 1
    out = capsys.readouterr().out
    assert "unknown driver 'acme.thermo_bath'" in out
    assert "install the package (pip install -e PATH) or name the driver by its file" in out


def test_v6_check_json_carries_the_hint(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["check", "--driver", "acme.thermo_bath", "--json"]) == 1
    assert "pip install -e PATH" in json.dumps(json.loads(capsys.readouterr().out))
