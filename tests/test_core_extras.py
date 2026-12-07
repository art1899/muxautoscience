"""Small core changes that drivers, simulators and front ends rely on.

Driver defaults for the transport, simulation settings on every simulated
path, twins of capabilities that build on each other, stop commands and
``precheck``, the wording of narrowed ranges, and the ``agent`` / ``server``
sections of the lab configuration.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict

from labmux import Capability, Device, Job, JobState, Lab, Maturity, Q, Risk, SafetyPolicy, command, prop
from labmux.config import AgentConfig, LabConfig, ServerConfig, build_lab, config_json_schema, load_config
from labmux.errors import ConfigurationError, InterlockError
from labmux.registry import Registry
from labmux.sim.base import SimDevice
from labmux.transports import EmulatedTransport, LineEmulator

pytestmark = pytest.mark.anyio


# --------------------------------------------------------------------------
# extra 1: driver defaults for the transport


class _Echo(LineEmulator):
    def handle(self, line: str) -> str:
        return "OK"


class RecordingTransport(EmulatedTransport):
    """A stream transport that remembers the settings it was built with."""

    simulated = False  # stands in for a real line

    def __init__(
        self,
        *,
        port: str = "",
        baudrate: int = 1200,
        parity: str = "N",
        terminator: str = "\n",
        timeout_s: float = 2.0,
    ) -> None:
        super().__init__(_Echo(), timeout_s=timeout_s)
        self.settings = {
            "port": port,
            "baudrate": baudrate,
            "parity": parity,
            "terminator": terminator,
            "timeout_s": timeout_s,
        }


class SocketTransport(EmulatedTransport):
    """A stream transport of another type: it has no line settings."""

    simulated = False

    def __init__(self, *, host: str = "", terminator: str = "\n", timeout_s: float = 2.0) -> None:
        super().__init__(_Echo(), timeout_s=timeout_s)
        self.settings = {"host": host, "terminator": terminator, "timeout_s": timeout_s}


class SerialThing(Device):
    """A driver whose manual prescribes 9600 baud, even parity and CR LF."""

    driver = "toy.serial_thing"
    transport_kind = "stream"
    transport_defaults: ClassVar[Mapping[str, Any]] = {
        "baudrate": 9600,
        "parity": "E",
        "terminator": "\r\n",
    }

    async def stop(self) -> None: ...

    @command(risk=Risk.SAFE)
    async def ping(self) -> str:
        """Ask the instrument whether it is there."""
        return "pong"


def _wired_registry(*drivers: type[Device]) -> Registry:
    reg = Registry(load_entry_points=False)
    for cls in drivers:
        reg.register("drivers", cls.driver, cls)
    reg.register("transports", "recording", RecordingTransport)
    reg.register("transports", "socket", SocketTransport)
    return reg


def _settings(lab: Any, device_id: str) -> dict[str, Any]:
    transport = lab.device(device_id).transport
    assert isinstance(transport, (RecordingTransport, SocketTransport))
    return transport.settings


def test_a_driver_has_no_transport_defaults_unless_it_declares_them() -> None:
    assert Device.transport_defaults == {}


def test_driver_transport_defaults_are_merged_under_the_sites_settings() -> None:
    config = {
        "devices": {
            "thing_1": {
                "driver": "toy.serial_thing",
                "transport": {"type": "recording", "port": "/dev/ttyUSB0", "baudrate": 19200},
            }
        }
    }
    lab = build_lab(config, registry=_wired_registry(SerialThing))
    assert _settings(lab, "thing_1") == {
        "port": "/dev/ttyUSB0",
        "baudrate": 19200,  # the site wins, key by key
        "parity": "E",  # from the driver
        "terminator": "\r\n",  # from the driver
        "timeout_s": 2.0,  # the transport's own default: neither said anything
    }


def test_a_driver_default_never_supplies_the_transport_type() -> None:
    config = {"devices": {"thing_1": {"driver": "toy.serial_thing", "transport": {"port": "/dev/ttyUSB0"}}}}
    with pytest.raises(ConfigurationError, match="a transport needs a 'type'"):
        build_lab(config, registry=_wired_registry(SerialThing))

    class Typed(SerialThing):
        """A driver that tries to choose the transport type itself."""

        driver = "toy.typed"
        transport_defaults: ClassVar[Mapping[str, Any]] = {"type": "recording", "baudrate": 9600}

    config = {"devices": {"thing_1": {"driver": "toy.typed", "transport": {"type": "recording"}}}}
    with pytest.raises(ConfigurationError, match=r"toy\.typed.*transport_defaults.*'type'"):
        build_lab(config, registry=_wired_registry(Typed))


@pytest.mark.parametrize(
    "bad",
    [
        ["baudrate", 9600],
        {"baudrate": object()},
        {9600: "baudrate"},
        {"line": {"parity": b"E"}},
        {"timeout_s": float("nan")},
    ],
)
def test_transport_defaults_must_be_a_plain_mapping_of_json_values(bad: Any) -> None:
    class Broken(SerialThing):
        """A driver whose defaults cannot be written into a configuration."""

        driver = "toy.broken_defaults"
        transport_defaults = bad

    config = {"devices": {"thing_1": {"driver": "toy.broken_defaults", "transport": {"type": "recording"}}}}
    with pytest.raises(ConfigurationError, match=r"toy\.broken_defaults.*transport_defaults"):
        build_lab(config, registry=_wired_registry(Broken))
    # ... and also where the driver is simulated or never gets a transport of its own.
    with pytest.raises(ConfigurationError, match=r"toy\.broken_defaults.*transport_defaults"):
        build_lab(config, registry=_wired_registry(Broken), simulate=True)


def test_a_shared_transport_takes_no_driver_defaults() -> None:
    config = {
        "transports": {"bus": {"type": "recording", "port": "/dev/ttyUSB1"}},
        "devices": {
            "a": {"driver": "toy.serial_thing", "transport": "bus"},
            "b": {"driver": "toy.serial_thing", "transport": "bus"},
        },
    }
    lab = build_lab(config, registry=_wired_registry(SerialThing))
    assert lab.device("a").transport is lab.device("b").transport
    assert _settings(lab, "a")["baudrate"] == 1200  # configured where it is defined, and only there
    assert _settings(lab, "a")["parity"] == "N"


def test_driver_defaults_the_chosen_transport_type_does_not_have_are_left_out() -> None:
    # The same instrument behind a serial-to-Ethernet bridge: a socket has no baud rate.
    config = {
        "devices": {
            "thing_1": {"driver": "toy.serial_thing", "transport": {"type": "socket", "host": "10.0.0.7"}}
        }
    }
    lab = build_lab(config, registry=_wired_registry(SerialThing))
    assert _settings(lab, "thing_1") == {"host": "10.0.0.7", "terminator": "\r\n", "timeout_s": 2.0}
    # What the site itself writes is still checked against the transport type.
    config["devices"]["thing_1"]["transport"]["baudrate"] = 9600
    with pytest.raises(ConfigurationError, match="unknown setting"):
        build_lab(config, registry=_wired_registry(SerialThing))


def test_the_class_attribute_is_not_changed_by_building_a_lab() -> None:
    before = dict(SerialThing.transport_defaults)
    config = {
        "devices": {
            "thing_1": {"driver": "toy.serial_thing", "transport": {"type": "recording", "parity": "O"}}
        }
    }
    build_lab(config, registry=_wired_registry(SerialThing))
    assert SerialThing.transport_defaults == before


# --------------------------------------------------------------------------
# extra 2: simulation settings reach every simulation


class ScaledOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_scale: float = 1.0
    seed: int | None = None
    gain: int = 1


class EmulatedThing(Device):
    """A real driver with a protocol emulator that models delays."""

    driver = "toy.emulated_thing"
    transport_kind = "stream"
    Options = ScaledOptions
    seen: ClassVar[list[Any]] = []

    @classmethod
    def simulator(cls, options: Any) -> EmulatedTransport:
        cls.seen.append(options)
        return EmulatedTransport(_Echo())

    async def stop(self) -> None: ...

    @command(risk=Risk.SAFE)
    async def ping(self) -> str:
        """Ask the instrument whether it is there."""
        return "pong"


class SdkThing(Device):
    """A real driver that wraps a vendor SDK and simulates itself."""

    driver = "toy.sdk_thing"
    Options = ScaledOptions
    self_simulating = True

    async def stop(self) -> None: ...

    @command(risk=Risk.SAFE)
    async def ping(self) -> str:
        """Ask the instrument whether it is there."""
        return "pong"


class PlainOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gain: int = 1


class PlainSdkThing(SdkThing):
    """A self-simulating driver whose options know nothing about simulated time."""

    driver = "toy.plain_sdk_thing"
    Options = PlainOptions


class NativeSim(SimDevice):
    """A simulator through and through (only a SimDevice may be maturity SIMULATED: fix list H7)."""

    driver = "toy.native_sim"
    maturity = Maturity.SIMULATED
    Options = ScaledOptions

    async def stop(self) -> None: ...

    @command(risk=Risk.SAFE)
    async def ping(self) -> str:
        """Ask the instrument whether it is there."""
        return "pong"


def _sim_registry() -> Registry:
    reg = _wired_registry(EmulatedThing, SdkThing, PlainSdkThing, NativeSim, SerialThing)
    return reg


def test_simulation_settings_reach_a_driver_simulated_through_its_emulator() -> None:
    EmulatedThing.seen.clear()
    config = {
        "simulation": {"time_scale": 50, "seed": 7},
        "devices": {"thing_1": {"driver": "toy.emulated_thing", "options": {"gain": 3}}},
    }
    lab = build_lab(config, registry=_sim_registry(), simulate=True)
    options = lab.device("thing_1").options
    assert (options.time_scale, options.seed, options.gain) == (50, 7, 3)  # type: ignore[attr-defined]
    # The emulator is built from the same options the device has.
    assert [(o.time_scale, o.seed, o.gain) for o in EmulatedThing.seen] == [(50, 7, 3)]
    assert lab.device("thing_1").simulated


def test_simulation_settings_reach_a_self_simulating_driver() -> None:
    config = {
        "simulation": {"time_scale": 20, "seed": 3},
        "devices": {
            "sdk_1": {"driver": "toy.sdk_thing", "simulate": True},
            "sdk_2": {"driver": "toy.plain_sdk_thing", "simulate": True, "options": {"gain": 2}},
        },
    }
    lab = build_lab(config, registry=_sim_registry())
    options = lab.device("sdk_1").options
    assert (options.time_scale, options.seed) == (20, 3)  # type: ignore[attr-defined]
    # Only fields the driver's Options model declares are filled in.
    assert lab.device("sdk_2").options.model_dump() == {"gain": 2}
    assert lab.time_scale == 20


def test_what_the_site_sets_for_a_simulated_driver_is_kept() -> None:
    EmulatedThing.seen.clear()
    config = {
        "simulation": {"time_scale": 50, "seed": 7},
        "devices": {
            "thing_1": {"driver": "toy.emulated_thing", "options": {"time_scale": 2, "seed": 11}},
            "sdk_1": {"driver": "toy.sdk_thing", "options": {"seed": 12}},
        },
    }
    lab = build_lab(config, registry=_sim_registry(), simulate=True)
    assert lab.device("thing_1").options.time_scale == 2  # type: ignore[attr-defined]
    assert lab.device("thing_1").options.seed == 11  # type: ignore[attr-defined]
    assert EmulatedThing.seen[0].time_scale == 2
    assert lab.device("sdk_1").options.seed == 12  # type: ignore[attr-defined]
    assert lab.device("sdk_1").options.time_scale == 50  # type: ignore[attr-defined]


def test_in_a_lab_with_real_devices_simulated_time_is_not_sped_up() -> None:
    EmulatedThing.seen.clear()
    config = {
        "simulation": {"time_scale": 50, "seed": 7},
        "devices": {
            "real_1": {"driver": "toy.serial_thing", "transport": {"type": "recording"}},
            "thing_1": {"driver": "toy.emulated_thing", "simulate": True},
            "sdk_1": {"driver": "toy.sdk_thing", "simulate": True},
            "sim_1": {"driver": "toy.native_sim"},
        },
    }
    lab = build_lab(config, registry=_sim_registry())
    for device_id in ("thing_1", "sdk_1", "sim_1"):
        options = lab.device(device_id).options
        assert (options.time_scale, options.seed) == (1.0, 7), device_id  # type: ignore[attr-defined]
    assert EmulatedThing.seen[0].time_scale == 1.0
    assert lab.time_scale == 1.0
    assert any("time_scale is ignored" in warning for warning in lab.warnings)


def test_a_real_device_gets_no_simulation_settings() -> None:
    class RealScaled(SerialThing):
        """A real driver whose options happen to have a time_scale field."""

        driver = "toy.real_scaled"
        Options = ScaledOptions

    config = {
        "simulation": {"time_scale": 50, "seed": 7},
        "devices": {"real_1": {"driver": "toy.real_scaled", "transport": {"type": "recording"}}},
    }
    lab = build_lab(config, registry=_wired_registry(RealScaled))
    options = lab.device("real_1").options
    assert (options.time_scale, options.seed) == (1.0, None)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# extra 6: configuration for the front ends


def test_the_agent_and_server_sections_have_defaults() -> None:
    config, _ = load_config({})
    assert isinstance(config, LabConfig)
    assert config.agent == AgentConfig(
        backend="anthropic", model=None, instructions="", options={}, limits={}
    )
    assert config.server == ServerConfig(host="127.0.0.1", port=8765)


def test_the_agent_and_server_sections_are_read() -> None:
    config, _ = load_config(
        {
            "agent": {
                "backend": "scripted",
                "model": "some-model",
                "instructions": "Speak German.",
                "options": {"base_url": "http://127.0.0.1:9", "retries": 2, "tags": ["a", None, 1.5]},
                "limits": {"max_turns": 12, "max_seconds": 90.5},
            },
            "server": {"host": "::1", "port": 9000},
        }
    )
    assert config.agent.backend == "scripted"
    assert config.agent.model == "some-model"
    assert config.agent.instructions == "Speak German."
    assert config.agent.options == {"base_url": "http://127.0.0.1:9", "retries": 2, "tags": ["a", None, 1.5]}
    assert config.agent.limits == {"max_turns": 12, "max_seconds": 90.5}
    assert isinstance(config.agent.limits["max_turns"], int)
    assert (config.server.host, config.server.port) == ("::1", 9000)


@pytest.mark.parametrize(
    ("section", "where"),
    [
        ({"agent": {"backend": ""}}, "agent.backend"),
        ({"agent": {"backend": 3}}, "agent.backend"),
        ({"agent": {"modle": "x"}}, "agent.modle"),
        ({"agent": {"instructions": "x" * 8001}}, "agent.instructions"),
        ({"agent": {"options": {"when": object()}}}, "agent.options"),
        ({"agent": {"options": {"x": float("inf")}}}, "agent.options"),
        ({"agent": {"options": {1: "x"}}}, "agent.options"),
        ({"agent": {"limits": {"max_turns": "many"}}}, "agent.limits"),
        ({"agent": {"limits": {"max_turns": True}}}, "agent.limits"),
        ({"agent": {"limits": {"max_turns": [1]}}}, "agent.limits"),
        ({"agent": {"limits": {"max_seconds": float("nan")}}}, "agent.limits"),
        ({"agent": {"limits": [1, 2]}}, "agent.limits"),
        ({"server": {"port": 0}}, "server.port"),
        ({"server": {"port": 65536}}, "server.port"),
        ({"server": {"port": "http"}}, "server.port"),
        ({"server": {"port": True}}, "server.port"),
        ({"server": {"host": ""}}, "server.host"),
        ({"server": {"host": "bench 3"}}, "server.host"),
        ({"server": {"hots": "127.0.0.1"}}, "server.hots"),
    ],
)
def test_mistakes_in_the_agent_and_server_sections_are_configuration_errors(
    section: dict[str, Any], where: str
) -> None:
    with pytest.raises(ConfigurationError, match=where.replace(".", r"\.")):
        load_config(section)


def test_instructions_of_exactly_8000_characters_are_accepted() -> None:
    config, _ = load_config({"agent": {"instructions": "x" * 8000}})
    assert len(config.agent.instructions) == 8000


def test_the_json_schema_describes_the_agent_and_server_sections() -> None:
    schema = config_json_schema()
    assert {"agent", "server"} <= set(schema["properties"])
    defs = schema["$defs"]
    agent = defs["AgentConfig"]
    assert set(agent["properties"]) == {"backend", "model", "instructions", "options", "limits"}
    assert agent["additionalProperties"] is False
    assert agent["properties"]["instructions"]["maxLength"] == 8000
    server = defs["ServerConfig"]
    assert set(server["properties"]) == {"host", "port", "public_url"}
    assert server["additionalProperties"] is False
    assert (server["properties"]["port"]["minimum"], server["properties"]["port"]["maximum"]) == (1, 65535)
    assert server["properties"]["host"]["default"] == "127.0.0.1"


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.10", "::1", "localhost", "LOCALHOST"])
def test_a_loopback_host_adds_no_warning(host: str) -> None:
    lab = build_lab({"server": {"host": host}}, registry=Registry(load_entry_points=False))
    assert not any("network interface" in warning for warning in lab.warnings)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "lab-pc.example.org"])
def test_a_host_that_is_not_loopback_adds_a_lab_warning(host: str) -> None:
    lab = build_lab({"server": {"host": host, "port": 9000}}, registry=Registry(load_entry_points=False))
    matching = [w for w in lab.warnings if "the console will listen on a network interface" in w]
    assert len(matching) == 1
    assert host in matching[0]
    assert "9000" in matching[0]


def test_the_configuration_module_does_not_import_the_agent_package() -> None:
    import subprocess
    import sys

    code = "import sys, labmux.config; sys.exit(int(any(m.startswith('labmux.agent') for m in sys.modules)))"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


# --------------------------------------------------------------------------
# extra 3: twins of capabilities that build on each other


class Level(Capability):
    """Read the fill level of a vessel."""

    capability_id = "toy_level"

    @prop(unit="mL")
    async def level_ml(self) -> float:
        """Current fill level."""


class LevelDosing(Level):
    """Dose into the vessel up to a level."""

    capability_id = "toy_level_dosing"

    @command(risk=Risk.MODERATE)
    async def fill_to(self, level_ml: Annotated[float, Q("mL", gt=0, le=500)]) -> None:
        """Fill up to the given level."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_filling(self) -> None:
        """Stop dosing."""


class SimLevel(Level):
    """Simulated toy_level."""

    def sim_init(self) -> None:
        self.sim_level_ml = 0.0

    async def level_ml(self) -> float:
        return self.sim_level_ml


class SimLevelDosing(SimLevel, LevelDosing):
    """Simulated toy_level_dosing: builds on the simulated level sensor."""

    async def sim_stop(self) -> None:
        return None

    async def fill_to(self, level_ml: float) -> None:
        self.sim_level_ml = level_ml

    async def stop_filling(self) -> None:
        return None


class Tank(Device, LevelDosing):
    """A real dosing tank without an emulator of its own."""

    driver = "toy.tank"
    transport_kind = "stream"

    async def stop(self) -> None: ...

    async def level_ml(self) -> float:
        return 0.0

    async def fill_to(self, level_ml: float) -> None: ...

    async def stop_filling(self) -> None: ...


async def test_a_twin_is_built_when_one_simulator_extends_another() -> None:
    from labmux.capability import class_interface
    from labmux.sim.twin import build_twin

    reg = Registry(load_entry_points=False)
    # Sorted by capability id the base comes first: (SimLevel, SimLevelDosing) cannot be linearised.
    reg.register("simulators", "toy_level", SimLevel)
    reg.register("simulators", "toy_level_dosing", SimLevelDosing)
    assert sorted(class_interface(Tank).capabilities) == ["toy_level", "toy_level_dosing"]
    twin_cls, missing = build_twin(Tank, registry=reg)
    assert missing == []
    # The simulator that another one already inherits from is not listed a second time.
    assert [base.__name__ for base in twin_cls.__bases__] == ["SimLevelDosing", "SimDevice"]
    twin = twin_cls("tank_1", simulated=True)
    await twin.connect()
    await twin.invoke("fill_to", {"level_ml": 120})
    assert await twin.read("level_ml") == 120
    assert sorted(twin.capabilities) == ["toy_level", "toy_level_dosing"]


def test_unrelated_simulators_keep_a_stable_order_in_a_twin() -> None:
    from labmux.sim.twin import build_twin
    from toys import Mixer, Thermal

    class SimThermal(Thermal):
        """Simulated toy_thermal."""

        async def set_target_temperature(self, temperature_c: float) -> None: ...

        async def stop_heating(self) -> None: ...

        async def temperature_c(self) -> float:
            return 20.0

        async def target_temperature_c(self) -> float | None:
            return None

    class SimMixer(Mixer):
        """Simulated toy_mixer."""

        async def start_mixing(self, speed_rpm: float, duration_s: float | None = None) -> None: ...

        async def describe_program(self, program: int = 1) -> dict[str, Any]:
            return {}

        async def run_program(self, steps: int = 5) -> dict[str, Any]:
            return {}

        async def home(self) -> None: ...

        async def stop_mixing(self) -> None: ...

        async def speed_rpm(self) -> float:
            return 0.0

        async def lid_closed(self) -> bool:
            return True

    from toys import ToyHeaterShaker

    reg = Registry(load_entry_points=False)
    reg.register("simulators", "toy_thermal", SimThermal)
    reg.register("simulators", "toy_mixer", SimMixer)
    twin_cls, _ = build_twin(ToyHeaterShaker, registry=reg)
    assert [base.__name__ for base in twin_cls.__bases__] == ["SimMixer", "SimThermal", "SimDevice"]
    # One class registered for two capabilities is one base, not two.
    reg2 = Registry(load_entry_points=False)
    reg2.register("simulators", "toy_level", SimLevelDosing)
    reg2.register("simulators", "toy_level_dosing", SimLevelDosing)
    twin_cls, _ = build_twin(Tank, registry=reg2)
    assert [base.__name__ for base in twin_cls.__bases__] == ["SimLevelDosing", "SimDevice"]


# --------------------------------------------------------------------------
# extra 4: stop commands are never held back by precheck


class LidShaker(Device):
    """A shaker whose driver refuses everything while the lid is open."""

    driver = "toy.lid_shaker"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.lid_open = False
        self.shaking = False
        self.prechecked: list[str] = []

    async def stop(self) -> None:
        self.shaking = False

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        self.prechecked.append(command)
        if self.lid_open:
            raise InterlockError("the lid is open", hint="Close the lid first.")

    @command(risk=Risk.LOW)
    async def start_shaking(self) -> None:
        """Start shaking."""
        self.shaking = True

    @command(risk=Risk.LOW, stop=True)
    async def stop_shaking(self) -> None:
        """Stop shaking."""
        self.shaking = False


async def test_a_stop_command_is_not_held_back_by_the_drivers_precheck() -> None:
    lab = Lab("lab", policy=SafetyPolicy(confirm_at="never"))
    shaker = lab.add_device(LidShaker("shaker_1"))
    assert isinstance(shaker, LidShaker)
    async with lab:
        assert (await lab.execute("shaker_1", "start_shaking")).state is JobState.SUCCEEDED
        shaker.lid_open = True
        shaker.prechecked.clear()
        with pytest.raises(InterlockError, match="the lid is open"):
            await lab.execute("shaker_1", "start_shaking")
        job = await lab.execute("shaker_1", "stop_shaking")
        assert job.state is JobState.SUCCEEDED and shaker.shaking is False
        # The interlock was not even consulted about the stop.
        assert shaker.prechecked == ["start_shaking"]
        # In a protocol too: validated, and run, with the lid open.
        shaker.shaking = True
        protocol = await lab.run_protocol([{"device": "shaker_1", "command": "stop_shaking"}], name="stop")
        assert isinstance(protocol, Job)
        await protocol.wait(2)
        assert protocol.state is JobState.SUCCEEDED and shaker.shaking is False
        assert "stop_shaking" not in shaker.prechecked
        check = await lab.preflight("shaker_1", "stop_shaking")
        assert not check.needs_approval and "stop_shaking" not in shaker.prechecked


async def test_a_simulated_device_does_not_ask_its_mixins_about_a_stop_command() -> None:
    from labmux.sim import SimDevice

    asked: list[str] = []

    class SimLidShaking(Capability):
        """A throw-away capability with a simulation in one class."""

        capability_id = "toy_lid_shaking"

        @command(risk=Risk.LOW)
        async def start_lid_shaking(self) -> None:
            """Start."""

        @command(risk=Risk.LOW, stop=True)
        async def stop_lid_shaking(self) -> None:
            """Stop."""

    class Impl(SimLidShaking):
        """The simulated implementation: its interlock refuses everything."""

        async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
            asked.append(command)
            raise InterlockError("the lid is open")

        async def start_lid_shaking(self) -> None: ...

        async def stop_lid_shaking(self) -> None: ...

    class SimLidShaker(Impl, SimDevice):
        """A simulated shaker."""

        driver = "sim.toy_lid_shaker"

    device = SimLidShaker("s_1")
    with pytest.raises(InterlockError):
        await device.precheck("start_lid_shaking", {})
    await device.precheck("stop_lid_shaking", {})  # not refused, not even asked
    assert asked == ["start_lid_shaking"]


# --------------------------------------------------------------------------
# extra 5: wording


class Dosing(Capability):
    """Dose a volume."""

    capability_id = "toy_dosing"

    @command(risk=Risk.MODERATE)
    async def dose(
        self,
        volume_ul: Annotated[float, Q("uL", gt=0, le=1000)],
        rate_ul_s: Annotated[float, Q("uL/s", gt=0, lt=50)] = 10.0,
        pause_s: Annotated[float, Q("s", ge=0)] = 0.0,
    ) -> None:
        """Dose the given volume."""


class Doser(Device, Dosing):
    """A doser whose smallest volume is 5 uL, inclusive."""

    driver = "toy.doser"
    limits: ClassVar[Mapping[str, Any]] = {"dose": {"volume_ul": {"min": 5}, "rate_ul_s": {"max": 20}}}

    async def stop(self) -> None: ...

    async def dose(self, volume_ul: float, rate_ul_s: float = 10.0, pause_s: float = 0.0) -> None: ...


def test_a_narrowed_range_is_worded_from_the_bounds_that_are_in_force() -> None:
    from labmux.capability import capability_spec

    declared = capability_spec(Dosing).commands["dose"]
    assert declared.ranges() == {
        "volume_ul": "above 0 to 1000 uL",
        "rate_ul_s": "above 0 to below 50 uL/s",
        "pause_s": "at least 0 s",
    }
    narrowed = Doser("doser_1").commands["dose"]
    schema = narrowed.params["properties"]
    # Both keywords are present now; the inclusive minimum of 5 is the one in force.
    assert (schema["volume_ul"]["minimum"], schema["volume_ul"]["exclusiveMinimum"]) == (5, 0)
    assert narrowed.ranges() == {
        "volume_ul": "5 to 1000 uL",  # the driver's minimum is inclusive: not "above 5"
        "rate_ul_s": "above 0 to 20 uL/s",  # the upper bound is now inclusive, the lower still exclusive
        "pause_s": "at least 0 s",
    }


def test_bounds_text_uses_the_stricter_bound_when_both_keywords_are_present() -> None:
    from labmux.model import _bounds_text

    assert _bounds_text({"minimum": 5}) == "at least 5"
    assert _bounds_text({"exclusiveMinimum": 5}) == "above 5"
    assert _bounds_text({"maximum": 5}) == "at most 5"
    assert _bounds_text({"exclusiveMaximum": 5}) == "below 5"
    assert _bounds_text({"minimum": 5, "exclusiveMinimum": 0}) == "at least 5"
    assert _bounds_text({"minimum": 0, "exclusiveMinimum": 5}) == "above 5"
    assert _bounds_text({"minimum": 5, "exclusiveMinimum": 5}) == "above 5"
    assert _bounds_text({"maximum": 20, "exclusiveMaximum": 50}) == "at most 20"
    assert _bounds_text({"minimum": 5, "exclusiveMinimum": 0, "maximum": 20, "exclusiveMaximum": 20}) == (
        "5 to below 20"
    )
    assert _bounds_text({}) == ""


def test_the_comment_on_always_confirm_names_no_command_the_standard_library_does_not_mark() -> None:
    import inspect

    from labmux import model
    from labmux.capability import capability_spec
    from labmux.registry import registry

    source = inspect.getsource(model.CommandSpec)
    comment = source[
        source.index("#: A human is asked every single time") : source.index("always_confirm: bool")
    ]
    assert "open a door" not in comment and "unlock a lid" not in comment
    door = capability_spec(registry.get("capabilities", "door_control"))
    assert not any(spec.always_confirm for spec in door.commands.values())


def test_the_simulation_docstring_shows_state_in_sim_prefixed_attributes() -> None:
    import re

    import labmux.sim.base as base

    doc = base.__doc__ or ""
    example = doc[doc.index("class SimShaking") : doc.index("class SimHeaterShaker")]
    assigned = re.findall(r"self\.(\w+) = ", example)
    assert assigned and all(name.startswith("sim_") for name in assigned)
    assert "sim_<something>" in doc
