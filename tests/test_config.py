"""Configuration loading, the plugin registry and simulation twins."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from labmux import Device, JobState, Risk, command
from labmux.config import build_lab, config_json_schema, load_config
from labmux.errors import ConfigurationError
from labmux.registry import Registry, resolve_driver
from labmux.sim import SimDevice
from labmux.transports import EmulatedTransport, LineEmulator
from toys import Mixer, SiteHeaterShaker, SiteThermal, SiteToyScale, ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio


class SimThermal(SiteThermal):
    """Simulated toy_site_thermal.

    The labs below are built from configurations, which lint the capabilities of their drivers
    against the standard library: they use the toys whose names stay clear of it (fix list H10).
    """

    def sim_init(self) -> None:
        self._t = 22.0
        self._target: float | None = None

    async def sim_stop(self) -> None:
        self._target = None

    async def set_target_temperature(self, temperature_c: float) -> None:
        self._target = self._t = temperature_c

    async def stop_heating(self) -> None:
        self._target = None

    async def calibrate(self) -> None:
        return None

    async def block_temperature_c(self) -> float:
        return self._t

    async def block_target_c(self) -> float | None:
        return self._target


class EchoEmulator(LineEmulator):
    def handle(self, line: str) -> str:
        return {"*IDN?": "ACME,BATH-1,0042,1.0", "T?": "25.0"}.get(line, "ERR")


class WiredBath(Device):
    """A bath that talks over a stream and has a protocol emulator."""

    driver = "toy.wired_bath"
    transport_kind = "stream"

    @classmethod
    def simulator(cls, options: Any) -> EmulatedTransport:
        return EmulatedTransport(EchoEmulator())

    async def stop(self) -> None: ...

    async def identify(self) -> dict[str, Any]:
        assert self.transport is not None
        vendor, model, serial, firmware = (await self.transport.ask("*IDN?")).split(",")  # type: ignore[attr-defined]
        return {"vendor": vendor, "model": model, "serial": serial, "firmware": firmware}

    @command(risk=Risk.SAFE)
    async def measure(self) -> float:
        """Read the bath temperature."""
        assert self.transport is not None
        return float(await self.transport.ask("T?"))  # type: ignore[attr-defined]


@pytest.fixture
def registry() -> Registry:
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "toy.heater_shaker", SiteHeaterShaker)
    reg.register("drivers", "toy.scale", SiteToyScale)
    reg.register("drivers", "toy.wired_bath", WiredBath)
    reg.register("simulators", "toy_site_thermal", SimThermal)
    reg.register("transports", "emulated_echo", _EchoTransport)
    return reg


class _EchoTransport(EmulatedTransport):
    def __init__(self, *, timeout_s: float = 2.0) -> None:
        super().__init__(EchoEmulator(), timeout_s=timeout_s)


CONFIG: dict[str, Any] = {
    "lab": {"name": "Bench 3", "description": "Sample prep."},
    "safety": {
        "confirm_at": "moderate",
        "allow": [
            {"device": "hs_1", "command": "start_mixing", "reason": "routine"},
            {"device": "hs_1", "command": "set_target_temperature", "reason": "routine"},
        ],
    },
    "devices": {
        "hs_1": {
            "driver": "toy.heater_shaker",
            "name": "Heater-shaker",
            "notes": "PCR plates only.",
            "options": {"ambient_c": 20},
            "limits": {"set_target_temperature": {"temperature_c": {"max": 70}}},
            "risks": {"set_target_temperature": "moderate"},
            "escalations": {
                "start_mixing": [{"param": "speed_rpm", "above": 1500, "risk": "high", "reason": "splashing"}]
            },
        },
        "scale_1": {"driver": "toy.scale"},
        "spare": {"driver": "toy.scale", "enabled": False},
    },
}


async def test_build_lab_from_mapping(registry: Registry) -> None:
    lab = build_lab(CONFIG, registry=registry)
    assert lab.name == "Bench 3"
    assert sorted(lab.devices) == ["hs_1", "scale_1"]
    hs = lab.device("hs_1")
    assert hs.name == "Heater-shaker"
    assert hs.notes == "PCR plates only."
    assert hs.options.ambient_c == 20  # type: ignore[attr-defined]
    assert hs.commands["set_target_temperature"].params["properties"]["temperature_c"]["maximum"] == 70
    assert hs.commands["set_target_temperature"].risk is Risk.MODERATE
    assert hs.commands["start_mixing"].escalations[-1].reason == "splashing"
    async with lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300})  # standing approval
        assert job.state is JobState.SUCCEEDED
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 1800})  # escalated beyond it
        assert job.state is JobState.DENIED


def test_yaml_file_with_env_interpolation_and_state_dir(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAB_NAME", "Room 2.14")
    path = tmp_path / "lab.yaml"
    path.write_text(
        textwrap.dedent(
            """
            lab:
              name: ${LAB_NAME}
              description: ${LAB_DESCRIPTION:-no description}
            devices:
              scale_1:
                driver: toy.scale
            """
        )
    )
    lab = build_lab(path, registry=registry)
    assert lab.name == "Room 2.14"
    assert lab.description == "no description"
    assert lab.audit.path == tmp_path / ".labmux" / "audit.jsonl"
    lab.estop.engage("test", "pat")
    assert (tmp_path / ".labmux" / "estop.json").exists()
    assert not (tmp_path / ".labmux" / "audit.jsonl").exists()  # nothing recorded yet

    monkeypatch.delenv("LAB_NAME")
    with pytest.raises(ConfigurationError, match="LAB_NAME is not set"):
        build_lab(path, registry=registry)


def test_all_problems_are_reported_together(registry: Registry) -> None:
    config = {
        "devices": {
            "a": {"driver": "toy.scales"},
            "b": {"driver": "toy.heater_shaker", "options": {"ambient": 1}},
            "c": {
                "driver": "toy.heater_shaker",
                "limits": {"set_temperature": {"temperature_c": {"max": 5}}},
            },
            "d": {"driver": "toy.wired_bath"},
            "Bad-Id": {"driver": "toy.scale"},
        }
    }
    with pytest.raises(ConfigurationError) as info:
        build_lab(config, registry=registry)
    problems = info.value.details["problems"]  # type: ignore[index]
    assert len(problems) == 5
    text = "\n".join(problems)
    assert "did you mean 'toy.scale'" in text
    assert "invalid options" in text
    assert "no command 'set_temperature'" in text
    assert "needs a transport" in text
    assert "invalid device id" in text


def test_schema_errors_point_at_the_place(registry: Registry) -> None:
    with pytest.raises(ConfigurationError, match=r"devices\.x\.drivr"):
        load_config({"devices": {"x": {"drivr": "toy.scale"}}})
    with pytest.raises(ConfigurationError, match="safety.confirm_at"):
        load_config({"safety": {"confirm_at": "sometimes"}})
    with pytest.raises(ConfigurationError, match="configuration format"):
        load_config({"labmux": 99})
    assert config_json_schema()["properties"]["devices"]


def test_interlocks_must_refer_to_real_things(registry: Registry) -> None:
    config = {
        "devices": {"scale_1": {"driver": "toy.scale"}},
        "safety": {
            "interlocks": [
                {"when": {"device": "scale_1"}, "require": {"device": "nope", "property": "x", "equals": 1}}
            ]
        },
    }
    with pytest.raises(ConfigurationError, match="unknown device 'nope'"):
        build_lab(config, registry=registry)


async def test_simulate_prefers_the_drivers_own_emulator(registry: Registry) -> None:
    config = {
        "devices": {
            "bath_1": {"driver": "toy.wired_bath", "transport": {"type": "serial", "port": "/dev/null"}}
        }
    }
    lab = build_lab(config, simulate=True, registry=registry)
    bath = lab.device("bath_1")
    assert type(bath) is WiredBath  # the real driver code ...
    assert bath.simulated  # ... against an emulated instrument
    assert lab.simulated
    async with lab:
        assert bath.identity["serial"] == "0042"
        assert (await lab.execute("bath_1", "measure")).result == 25.0
        assert "simulated" in lab.describe()


async def test_shared_and_inline_transports(registry: Registry) -> None:
    config = {
        "transports": {"bus": {"type": "emulated_echo"}},
        "devices": {
            "bath_1": {"driver": "toy.wired_bath", "transport": "bus"},
            "bath_2": {"driver": "toy.wired_bath", "transport": "bus"},
            "bath_3": {"driver": "toy.wired_bath", "transport": {"type": "emulated_echo", "timeout_s": 1}},
        },
    }
    lab = build_lab(config, registry=registry)
    assert lab.device("bath_1").transport is lab.device("bath_2").transport
    assert lab.device("bath_3").transport is not lab.device("bath_1").transport
    async with lab:
        assert (await lab.execute("bath_2", "measure")).result == 25.0
    assert not lab.device("bath_1").transport.is_open  # type: ignore[union-attr]

    with pytest.raises(ConfigurationError, match="no shared transport named 'buss'"):
        build_lab({"devices": {"b": {"driver": "toy.wired_bath", "transport": "buss"}}}, registry=registry)
    with pytest.raises(ConfigurationError, match="unknown setting"):
        build_lab(
            {
                "devices": {
                    "b": {"driver": "toy.wired_bath", "transport": {"type": "emulated_echo", "baud": 9600}}
                }
            },
            registry=registry,
        )


async def test_generic_twin_stands_in_for_a_driver_without_emulator(registry: Registry) -> None:
    lab = build_lab(CONFIG, simulate=True, registry=registry)
    twin = lab.device("hs_1")
    assert isinstance(twin, SimDevice)
    assert twin.simulated
    assert twin.descriptor().driver == "toy.heater_shaker"
    assert twin.descriptor().maturity.value == "simulated"
    # Only toy_site_thermal has a registered simulator; the rest is reported, not invented.
    assert set(twin.capabilities) == {"toy_site_thermal"}
    assert "calibrate" not in twin.commands  # the real driver does not offer it either
    assert any("toy_mixer" in w and "self_destruct" in w for w in lab.warnings)
    assert any("settings for start_mixing are not applied" in w for w in lab.warnings)
    # The driver's and the site's limits carry over to the twin.
    assert twin.commands["set_target_temperature"].params["properties"]["temperature_c"]["maximum"] == 70
    assert twin.commands["set_target_temperature"].risk is Risk.MODERATE
    async with lab:
        job = await lab.execute("hs_1", "set_target_temperature", {"temperature_c": 37})
        assert job.state is JobState.SUCCEEDED
        assert (await lab.read("hs_1", ["block_temperature_c"]))["block_temperature_c"]["value"] == 37
        await lab.emergency_stop("test")
        assert (await lab.read("hs_1", ["block_target_c"]))["block_target_c"]["value"] is None


def test_simulated_runs_keep_their_own_state(tmp_path: Path, registry: Registry) -> None:
    path = tmp_path / "lab.yaml"
    path.write_text("devices:\n  scale_1:\n    driver: toy.scale\n")
    registry.register("simulators", "toy_site_scale", _SimScale)
    real = build_lab(path, registry=registry)
    sim = build_lab(path, simulate=True, registry=registry)
    assert real.audit.path == tmp_path / ".labmux" / "audit.jsonl"
    assert sim.audit.path == tmp_path / ".labmux" / "simulated" / "audit.jsonl"
    sim.estop.engage("rehearsal", "pat")
    assert not build_lab(path, registry=registry).estop.engaged


class _SimScale(SiteToyScale):
    """Stand-in simulator for toy_site_scale."""


def test_time_scale_only_applies_to_fully_simulated_labs(registry: Registry) -> None:
    registry.register("simulators", "toy_site_scale", _SimScale)
    config = {"simulation": {"time_scale": 50}, "devices": {"scale_1": {"driver": "toy.scale"}}}
    real = build_lab(config, registry=registry)
    assert real.time_scale == 1.0
    assert any("time_scale is ignored" in w for w in real.warnings)
    sim = build_lab(config, simulate=True, registry=registry)
    assert sim.time_scale == 50


# ---------------------------------------------------------------- registry


def test_registry_lookup_and_suggestions(registry: Registry) -> None:
    assert registry.get("drivers", "toy.scale") is SiteToyScale
    assert "toy.scale" in registry.names("drivers")
    with pytest.raises(ConfigurationError, match="did you mean 'toy.scale'"):
        registry.get("drivers", "toy.scal")
    with pytest.raises(ConfigurationError, match="unknown plugin group"):
        registry.get("gadgets", "x")


def test_names_cannot_be_taken_over(registry: Registry) -> None:
    registry.register("drivers", "toy.scale", SiteToyScale)  # same object: fine
    with pytest.raises(ConfigurationError, match="already provided"):
        registry.register("drivers", "toy.scale", ToyHeaterShaker)


def test_resolve_driver_forms(tmp_path: Path, registry: Registry) -> None:
    assert resolve_driver("toy.scale", registry=registry) is SiteToyScale
    assert resolve_driver("toys:ToyScale", registry=registry) is ToyScale
    (tmp_path / "my_driver.py").write_text(
        textwrap.dedent(
            '''
            from labmux import Device, Risk, command

            class Lamp(Device):
                """A lamp."""

                async def stop(self) -> None: ...

                @command(risk=Risk.LOW)
                async def switch_on(self) -> None:
                    """Switch the lamp on."""
            '''
        )
    )
    lamp = resolve_driver("./my_driver.py:Lamp", base_dir=tmp_path, registry=registry)
    assert lamp.__name__ == "Lamp"
    assert resolve_driver("my_driver.py:Lamp", base_dir=tmp_path, registry=registry) is lamp
    with pytest.raises(ConfigurationError, match="defines no 'Lump'"):
        resolve_driver("./my_driver.py:Lump", base_dir=tmp_path, registry=registry)
    with pytest.raises(ConfigurationError, match="not a labmux Device"):
        resolve_driver("toys:Mixer", registry=registry)
    with pytest.raises(ConfigurationError, match="cannot import"):
        resolve_driver("no_such_module_xyz:Thing", registry=registry)
    assert Mixer.capability_id == "toy_mixer"


def test_broken_plugins_are_reported_not_fatal() -> None:
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "broken.one", "no_such_module_xyz:Thing")
    assert "broken.one" in reg.names("drivers")  # listing loads nothing
    with pytest.raises(ConfigurationError, match="could not be loaded"):
        reg.get("drivers", "broken.one")


def test_the_default_registry_reads_entry_points_without_crashing() -> None:
    from labmux.registry import registry as default

    assert isinstance(default.names("drivers"), list)
    assert isinstance(default.problems, list)
