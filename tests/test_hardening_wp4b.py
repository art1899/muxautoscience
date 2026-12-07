"""Work package 4, second half: the driver author's side.

Regression tests for the decisions 11-17 of the brief (DRV-1, DRV-4, DRV-5,
DRV-8, DRV-9, DRV-11, DRV-12) and for the requests from the engineers who wrote
drivers, simulators and bridges (the N-items of the work package's notes).
Each test is modelled on the reviewer's reproducer or on the request, and
failed on the tree before this work package.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict
from typing_extensions import TypedDict  # pydantic needs it before Python 3.12

from conftest import Approver
from labmux import (
    CallContext,
    Capability,
    Device,
    DeviceState,
    Escalation,
    Lab,
    Maturity,
    Q,
    Risk,
    SafetyPolicy,
    command,
    prop,
    result_type,
)
from labmux.config import build_lab
from labmux.device import _RESERVED, RESERVED_NAMES
from labmux.errors import (
    CommunicationError,
    ConfigurationError,
    DriverError,
    IdentityMismatchError,
    InvalidParametersError,
    LabmuxError,
)
from labmux.jobs import JobState
from labmux.model import CommandSpec, PropertySpec
from labmux.registry import Registry
from labmux.schema import empty_params_schema
from labmux.sim.base import SimDevice
from labmux.tools import Toolset
from labmux.transports.base import BaseTransport
from toys import Mixer, SiteHeaterShaker, SiteThermal, Thermal, ToyCentrifuge, ToyHeaterShaker, ToyPrototype

pytestmark = pytest.mark.anyio


def _registry(**drivers: type[Device]) -> Registry:
    reg = Registry(load_entry_points=False)
    for name, cls in drivers.items():
        reg.register("drivers", name.replace("__", "."), cls)
    return reg


# --------------------------------------------------------------------------
# N1: withdrawing an optional member in setup()


class _HeaterOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    has_calibration: bool = True
    has_sensor: bool = True


class _OptionalHeater(Device, Thermal):
    """A heater whose models differ in what they offer."""

    maturity = Maturity.VERIFIED
    Options = _HeaterOptions

    def setup(self) -> None:
        if not self.options.has_calibration:
            self.remove_command("calibrate")
        if not self.options.has_sensor:
            self.remove_property("ambient_c")

    async def stop(self) -> None:
        return None

    async def set_target_temperature(self, temperature_c: float) -> None:
        return None

    async def stop_heating(self) -> None:
        return None

    async def calibrate(self) -> None:
        return None

    async def temperature_c(self) -> float:
        return 20.0

    async def target_temperature_c(self) -> float | None:
        return None

    @prop
    async def ambient_c(self) -> float:
        """Temperature of the room, from a sensor some models have."""
        return 21.0


class _SiteHeater(Device, SiteThermal):
    """The same heater for labs built from a configuration.

    Its capability is the toy whose member names stay clear of the standard library, against which
    a lab built from a configuration lints its drivers' capabilities (fix list H10).
    """

    maturity = Maturity.VERIFIED
    Options = _HeaterOptions

    async def stop(self) -> None:
        return None

    async def set_target_temperature(self, temperature_c: float) -> None:
        return None

    async def stop_heating(self) -> None:
        return None

    async def calibrate(self) -> None:
        return None

    async def block_temperature_c(self) -> float:
        return 20.0

    async def block_target_c(self) -> float | None:
        return None


def test_setup_can_withdraw_an_optional_member_this_instrument_lacks() -> None:
    full = _OptionalHeater("h_1")
    assert "calibrate" in full.commands and "ambient_c" in full.properties
    bare = _OptionalHeater("h_2", options={"has_calibration": False, "has_sensor": False})
    assert "calibrate" not in bare.commands
    assert "ambient_c" not in bare.properties
    assert "calibrate" not in bare.descriptor().to_dict()["commands"]
    assert bare.capabilities == {"toy_thermal": "1.0"}


@pytest.mark.parametrize(
    ("kind", "name", "says"),
    [
        ("command", "set_target_temperature", "required by capability 'toy_thermal'"),
        ("property", "temperature_c", "required by capability 'toy_thermal'"),
        ("command", "stop_fan", "is a stop command"),
        ("command", "no_such_thing", "has no command"),
    ],
)
def test_a_required_member_or_a_stop_command_cannot_be_withdrawn(kind: str, name: str, says: str) -> None:
    class Greedy(_OptionalHeater):
        @command(risk=Risk.LOW, stop=True)
        async def stop_fan(self) -> None:
            """Stop the cooling fan (a command of this driver's own)."""

        def setup(self) -> None:
            if kind == "command":
                self.remove_command(name)
            else:
                self.remove_property(name)

    with pytest.raises(ConfigurationError, match=says):
        Greedy("h_1")


def test_members_are_withdrawn_only_while_the_device_is_built() -> None:
    heater = _OptionalHeater("h_1")
    with pytest.raises(ConfigurationError, match="only be withdrawn while the device is set up"):
        heater.remove_command("calibrate")
    assert "calibrate" in heater.commands


# --------------------------------------------------------------------------
# N2: the transport types a driver works with


class _SerialOnly(Device, Mixer):
    """An instrument whose protocol only exists on RS-232."""

    maturity = Maturity.VERIFIED
    transport_kind = "stream"
    transport_types = ("serial",)

    async def stop(self) -> None:
        return None

    async def start_mixing(self, speed_rpm: float, duration_s: float | None = None) -> None:
        return None

    async def describe_program(self, program: int = 1) -> dict[str, Any]:
        return {}

    async def run_program(self, steps: int = 5) -> dict[str, Any]:
        return {}

    async def home(self) -> None:
        return None

    async def stop_mixing(self) -> None:
        return None

    async def speed_rpm(self) -> float:
        return 0.0

    async def lid_closed(self) -> bool:
        return True


def test_a_device_is_refused_a_transport_type_its_driver_does_not_work_with(tmp_path: Path) -> None:
    config = {
        "devices": {
            "mix_1": {
                "driver": "test.serial_only",
                "transport": {"type": "tcp", "host": "127.0.0.1", "port": 9},
            }
        }
    }
    with pytest.raises(ConfigurationError, match="works only with transports of type 'serial', not 'tcp'"):
        build_lab(config, base_dir=tmp_path, registry=_registry(test__serial_only=_SerialOnly))
    shared = {
        "transports": {"bus": {"type": "tcp", "host": "127.0.0.1", "port": 9}},
        "devices": {"mix_1": {"driver": "test.serial_only", "transport": "bus"}},
    }
    with pytest.raises(ConfigurationError, match="works only with transports of type 'serial'"):
        build_lab(shared, base_dir=tmp_path, registry=_registry(test__serial_only=_SerialOnly))


def test_a_driver_without_transport_types_takes_any_transport_of_its_kind(tmp_path: Path) -> None:
    class AnyStream(_SerialOnly):
        transport_types = ()

    config = {
        "devices": {
            "mix_1": {
                "driver": "test.any_stream",
                "transport": {"type": "tcp", "host": "127.0.0.1", "port": 9},
            }
        }
    }
    lab = build_lab(config, base_dir=tmp_path, registry=_registry(test__any_stream=AnyStream))
    assert lab.device("mix_1").transport is not None
    assert Device.transport_types == ()


# --------------------------------------------------------------------------
# N3: the reserved names have a public name


def test_the_reserved_member_names_are_public() -> None:
    assert _RESERVED is RESERVED_NAMES
    assert {"state", "stop", "connect", "annotate", "remove_command", "stop_timeout_s"} <= RESERVED_NAMES
    import labmux.device

    assert "RESERVED_NAMES" in labmux.device.__all__


# --------------------------------------------------------------------------
# N15: a device-specific note on a capability member


class _AnnotatedHeater(_OptionalHeater):
    def setup(self) -> None:
        self.annotate("stop_heating", "On this model the element stays hot for about a minute.")
        self.annotate("temperature_c", "Measured at the block, not in the sample.")


def test_a_driver_can_add_a_note_to_a_capability_members_description() -> None:
    heater = _AnnotatedHeater("h_1")
    capability_text = _OptionalHeater("h_2").commands["stop_heating"].description
    stop = heater.commands["stop_heating"].description
    assert stop.startswith(capability_text)
    assert stop.endswith("\n\nOn this model the element stays hot for about a minute.")
    assert heater.properties["temperature_c"].description.endswith(
        "Measured at the block, not in the sample."
    )
    shown = heater.descriptor().to_dict()
    assert shown["commands"]["stop_heating"]["description"] == stop


@pytest.mark.parametrize(
    ("note", "says"),
    [
        ("", "is empty"),
        ("line one\nline two", "not printable ASCII"),
        ("‮evil", "not printable ASCII"),
        ("x" * 501, "at most 500"),
    ],
)
def test_a_note_is_bounded_printable_text(note: str, says: str) -> None:
    class Noisy(_OptionalHeater):
        def setup(self) -> None:
            self.annotate("calibrate", note)

    with pytest.raises(ConfigurationError, match=says):
        Noisy("h_1")


def test_notes_only_add_and_only_while_the_device_is_built() -> None:
    class Verbose(_OptionalHeater):
        def setup(self) -> None:
            for _ in range(3):
                self.annotate("calibrate", "x" * 400)

    with pytest.raises(ConfigurationError, match="would exceed 1000 characters"):
        Verbose("h_1")

    class Unknown(_OptionalHeater):
        def setup(self) -> None:
            self.annotate("calibrat", "A note.")

    with pytest.raises(ConfigurationError, match="no command or property 'calibrat'"):
        Unknown("h_1")
    heater = _OptionalHeater("h_1")
    with pytest.raises(ConfigurationError, match="while the device is set up"):
        heater.annotate("calibrate", "Too late.")


# --------------------------------------------------------------------------
# N16: a connection that fails after on_connect() is undone; the identity
# check can be called by the driver


class _Bridge(_OptionalHeater):
    """Holds a connection of its own, opened in on_connect()."""

    def setup(self) -> None:
        self.open_sessions = 0
        self.acted = False
        self.identify_fails = False
        self.disconnect_fails = False

    async def on_connect(self) -> None:
        self.open_sessions += 1

    async def on_disconnect(self) -> None:
        if self.disconnect_fails:
            raise RuntimeError("session already gone")
        self.open_sessions -= 1

    async def identify(self) -> dict[str, Any]:
        if self.identify_fails:
            raise CommunicationError("no answer to the identity query")
        return {"serial": "B-7"}


async def test_a_connection_that_fails_after_on_connect_is_undone() -> None:
    bridge = _Bridge("b_1")
    bridge.identify_fails = True
    with pytest.raises(CommunicationError):
        await bridge.connect()
    assert bridge.open_sessions == 0
    assert bridge.state.value == "error"

    wrong = _Bridge("b_2")
    wrong.expect_identity = {"serial": "B-8"}
    with pytest.raises(IdentityMismatchError):
        await wrong.connect()
    assert wrong.open_sessions == 0


async def test_an_on_disconnect_that_fails_while_undoing_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _Bridge("b_1")
    bridge.identify_fails = True
    bridge.disconnect_fails = True
    with caplog.at_level(logging.WARNING, logger="labmux.device"), pytest.raises(CommunicationError):
        await bridge.connect()
    assert "session already gone" in caplog.text


async def test_a_driver_checks_the_identity_before_it_acts() -> None:
    class Homing(_Bridge):
        async def on_connect(self) -> None:
            self.check_identity(await self.identify())
            self.acted = True  # homes the axes

    robot = Homing("r_1")
    robot.expect_identity = {"serial": "B-8"}
    with pytest.raises(IdentityMismatchError, match="serial is 'B-7', expected 'B-8'"):
        await robot.connect()
    assert robot.acted is False
    right = Homing("r_2")
    right.expect_identity = {"serial": "B-*"}
    await right.connect()
    assert right.acted is True
    right._check_identity()  # the private name stays as an alias


# --------------------------------------------------------------------------
# N17: a connect time-out of a device's own; N19: the stop time-out is known
# to the driver


class _SlowStarter(_OptionalHeater):
    async def on_connect(self) -> None:
        await asyncio.sleep(0.15)


async def test_a_device_can_have_a_connect_time_out_of_its_own() -> None:
    lab = Lab("t", policy=SafetyPolicy(connect_timeout_s=0.05))
    lab.add_device(_SlowStarter("patient"), connect_timeout_s=10)
    lab.add_device(_SlowStarter("hasty"))
    assert lab.connect_timeout_s("patient") == 10.0
    assert lab.connect_timeout_s("hasty") == 0.05
    async with lab:
        assert lab.device("patient").state.value == "idle"
        assert lab.device("hasty").state.value == "error"
        assert "within 0.05 s" in lab.device("hasty").last_error["message"]  # type: ignore[index]


@pytest.mark.parametrize("value", [0, -1, 3601, True, "10"])
def test_a_devices_connect_time_out_is_bounded(value: Any) -> None:
    lab = Lab("t")
    with pytest.raises(ConfigurationError, match="connect_timeout_s"):
        lab.add_device(_OptionalHeater("h_1"), connect_timeout_s=value)


def test_the_connect_time_out_of_a_device_comes_from_its_configuration(tmp_path: Path) -> None:
    config = {
        "devices": {
            "h_1": {"driver": "test.heater", "connect_timeout_s": 600},
            "h_2": {"driver": "test.heater"},
        }
    }
    lab = build_lab(config, base_dir=tmp_path, registry=_registry(test__heater=_SiteHeater))
    assert lab.connect_timeout_s("h_1") == 600
    assert lab.connect_timeout_s("h_2") == lab.policy.connect_timeout_s
    with pytest.raises(ConfigurationError, match="connect_timeout_s"):
        build_lab(
            {"devices": {"h_1": {"driver": "test.heater", "connect_timeout_s": 7200}}},
            base_dir=tmp_path,
            registry=_registry(test__heater=_SiteHeater),
        )


def test_a_driver_knows_how_long_the_lab_waits_for_its_stop() -> None:
    heater = _OptionalHeater("h_1")
    assert heater.stop_timeout_s == 10.0
    lab = Lab("t", policy=SafetyPolicy(stop_timeout_s=4.5))
    lab.add_device(heater)
    assert heater.stop_timeout_s == 4.5


# --------------------------------------------------------------------------
# N9: an experimental driver run as a simulation is not supervised for being experimental


@pytest.mark.parametrize("simulated", [True, False])
async def test_an_experimental_driver_is_supervised_only_on_real_hardware(simulated: bool) -> None:
    lab = Lab("t")  # default policy: supervise_experimental, confirm_simulated
    lab.add_device(ToyPrototype("proto", simulated=simulated))
    approver = Approver(True)
    ctx = CallContext(actor="pat", approver=approver, approver_trust="operator")
    async with lab:
        job = await lab.execute("proto", "tare", {}, ctx=ctx)
    assert job.state is JobState.SUCCEEDED
    assert len(approver.requests) == (0 if simulated else 1)


# --------------------------------------------------------------------------
# N8: relative paths in driver options; N20: shared transports of simulated devices


class _FileOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    features_dir: Path
    ca_file: Path | None = None
    label: str = "./not-a-path"


class _FileDriver(_SiteHeater):
    Options = _FileOptions

    def setup(self) -> None:
        return None


def test_a_relative_path_in_a_driver_option_is_taken_from_the_configuration_file(tmp_path: Path) -> None:
    # Absolute on this platform: /srv/features, or on Windows C:\srv\features - there a path needs a
    # drive to be absolute, and one without is taken on the drive of the configuration file.
    absolute = Path(tmp_path.anchor, "srv", "features")
    config = {
        "devices": {
            "h_1": {
                "driver": "test.files",
                "options": {"features_dir": "features", "ca_file": "certs/ca.pem", "label": "./x"},
            },
            "h_2": {"driver": "test.files", "options": {"features_dir": str(absolute)}},
        }
    }
    lab = build_lab(config, base_dir=tmp_path, registry=_registry(test__files=_FileDriver))
    one: Any = lab.device("h_1").options
    assert one.features_dir == tmp_path / "features"
    assert one.ca_file == tmp_path / "certs" / "ca.pem"
    assert one.label == "./x"  # not declared as a path: left alone
    two: Any = lab.device("h_2").options
    assert two.features_dir == absolute and two.ca_file is None


class _NeedsPyserial(BaseTransport):
    kind = "stream"

    @classmethod
    def from_config(cls, settings: Any) -> BaseTransport:
        raise ConfigurationError("pyserial is not installed", hint="pip install 'labmux[serial]'")


def test_a_shared_transport_whose_devices_are_all_simulated_is_not_built(tmp_path: Path) -> None:
    class BusMixer(_SerialOnly):
        transport_types = ("test_serial",)

    reg = _registry(test__mixer=BusMixer)
    reg.register("transports", "test_serial", _NeedsPyserial)
    config = {
        "transports": {
            "bus": {"type": "test_serial", "port": "/dev/ttyUSB0"},
            "spare": {"type": "test_serial"},
        },
        "devices": {
            "mix_1": {"driver": "test.mixer", "transport": "bus", "simulate": True},
            "mix_2": {"driver": "test.mixer", "transport": "bus", "simulate": True},
        },
    }
    lab = build_lab(config, base_dir=tmp_path, registry=reg)
    assert lab.device("mix_1").simulated and lab.device("mix_2").simulated
    assert any("not built" in w and "'bus'" in w and "'spare'" in w for w in lab.warnings)
    # One real device on the bus: the transport is needed, and its absence is reported.
    config["devices"]["mix_2"]["simulate"] = False  # type: ignore[index]
    with pytest.raises(ConfigurationError, match="pyserial is not installed"):
        build_lab(config, base_dir=tmp_path, registry=reg)


# --------------------------------------------------------------------------
# Decision 11 (DRV-1): a limit is never bypassed by leaving a parameter out


class _ShortPrograms(ToyHeaterShaker):
    """The reviewer's driver: at most 3 program steps (the capability's default is 5)."""

    limits = {**ToyHeaterShaker.limits, "run_program": {"steps": {"max": 3}}}


async def test_a_limit_that_excludes_a_default_makes_the_parameter_required() -> None:
    lab = Lab("t", policy=SafetyPolicy(confirm_at="never"))
    hs = lab.add_device(_ShortPrograms("hs_1"))
    cf = lab.add_device(ToyCentrifuge("cf_1"), limits={"pulse": {"duration_s": {"max": 0.5}}})
    shown = lab.describe_device("hs_1")["commands"]["run_program"]["params"]
    assert "default" not in shown["properties"]["steps"] and "steps" in shown["required"]
    assert "run_program: the limit on steps excludes its default 5: the parameter must be given." in hs.notes
    pulse = lab.describe_device("cf_1")["commands"]["pulse"]["params"]
    assert "default" not in pulse["properties"]["duration_s"] and "duration_s" in pulse["required"]
    assert "excludes its default 1.0" in lab.describe_device("cf_1")["notes"]
    async with lab:
        for device_id, command_name in (("hs_1", "run_program"), ("cf_1", "pulse")):
            with pytest.raises(InvalidParametersError, match="missing required parameter"):
                await lab.execute(device_id, command_name, {})
        assert (await lab.execute("hs_1", "run_program", {"steps": 2})).state is JobState.SUCCEEDED
    assert isinstance(hs, ToyHeaterShaker) and hs.calls == [("run_program", {"steps": 2})]
    assert isinstance(cf, ToyCentrifuge) and cf.pulses == 0


def test_a_limit_that_keeps_the_default_leaves_it_alone() -> None:
    device = ToyHeaterShaker("hs_1")
    device.apply_overrides(
        limits={"run_program": {"steps": {"max": 50}}, "start_mixing": {"duration_s": {"max": 9}}}
    )
    params = device.commands["run_program"].params
    assert params["properties"]["steps"]["default"] == 5 and "steps" not in params["required"]
    mixing = device.commands["start_mixing"].params  # an optional parameter: null stays "not set"
    assert mixing["properties"]["duration_s"]["default"] is None and "duration_s" not in mixing["required"]
    assert "excludes" not in device.notes


def test_a_default_outside_its_own_range_is_refused_where_the_capability_is_written() -> None:
    with pytest.raises(ConfigurationError, match="the default 0 of parameter 'speed_rpm' is not a value"):

        class Stirring(Capability):
            """Stir."""

            capability_id = "test_bad_default"

            @command(risk=Risk.MODERATE)
            async def stir(self, speed_rpm: Annotated[float, Q("rpm", ge=100, le=500)] = 0) -> None:
                """Stir at a speed."""


async def test_whatever_a_schema_says_a_default_is_validated_before_it_reaches_the_handler() -> None:
    seen: list[dict[str, Any]] = []

    class Runtime(_OptionalHeater):
        def setup(self) -> None:
            async def handler(params: dict[str, Any]) -> None:
                seen.append(params)

            self.add_command(
                CommandSpec(
                    name="pump",
                    description="Pump some cycles.",
                    params={
                        "type": "object",
                        "properties": {"cycles": {"type": "integer", "maximum": 3, "default": 5}},
                        "additionalProperties": False,
                    },
                    risk=Risk.LOW,
                ),
                handler,
            )

    device = Runtime("p_1")
    await device.connect()
    with pytest.raises(InvalidParametersError, match="cycles = 5 is above the maximum of 3"):
        await device.invoke("pump", {})
    assert seen == []


# --------------------------------------------------------------------------
# Decision 17 (DRV-12): a driver or a site can only narrow


def test_a_driver_limit_looser_than_the_capability_is_refused_where_the_driver_is_written() -> None:
    with pytest.raises(ConfigurationError, match=r"max 300 is wider than the capability allows \(max 150\)"):

        class HotPlate(ToyHeaterShaker):
            """Goes to 300 degC, says its author."""

            limits = {"set_target_temperature": {"temperature_c": {"max": 300}}}


def test_a_site_limit_looser_than_the_device_is_refused_when_the_lab_is_built(tmp_path: Path) -> None:
    config = {
        "devices": {
            "hs_1": {
                "driver": "test.heater_shaker",
                "limits": {"set_target_temperature": {"temperature_c": {"max": 130}}},
            }
        }
    }
    with pytest.raises(ConfigurationError, match=r"max 130 is wider than the device allows \(max 120\)"):
        build_lab(config, base_dir=tmp_path, registry=_registry(test__heater_shaker=SiteHeaterShaker))
    config["devices"]["hs_1"]["limits"] = {"start_mixing": {"duration_s": {"min": -1}}}
    with pytest.raises(ConfigurationError, match=r"min -1 is wider than the device allows \(above 0\)"):
        build_lab(config, base_dir=tmp_path, registry=_registry(test__heater_shaker=SiteHeaterShaker))


# --------------------------------------------------------------------------
# Decision 12 (DRV-4): one set of invariants for every route


def _spec(**fields: Any) -> CommandSpec:
    base: dict[str, Any] = {
        "name": "open_valve",
        "description": "Open the valve.",
        "params": empty_params_schema(),
        "risk": Risk.MODERATE,
    }
    return CommandSpec(**{**base, **fields})


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        ({"name": "Start Shaking!"}, "is not snake_case"),
        ({"description": "  "}, "has no description"),
        ({"params": {"type": "object", "properties": {}}}, "accepts no other parameters"),
        ({"params": {"type": "array"}}, "must be an object schema"),
        ({"escalations": (Escalation("speed_rpm", Risk.HIGH, above=1),)}, "unknown parameter 'speed_rpm'"),
        ({"timeout_s": -5}, "timeout_s must be a positive number"),
        ({"timeout_s": 0}, "timeout_s must be a positive number"),
        ({"risk": Risk.HIGH, "stop": True}, "a stop command must be risk: low"),
        ({"risk": "loud"}, "not a risk level"),
    ],
)
def test_a_command_spec_holds_the_invariants_whoever_creates_it(fields: dict[str, Any], says: str) -> None:
    with pytest.raises(ConfigurationError, match=says):
        _spec(**fields)


def test_a_risk_given_as_a_word_or_a_number_is_read_as_a_risk() -> None:
    assert _spec(risk="high").risk is Risk.HIGH
    assert _spec(risk=3).risk is Risk.HIGH


def test_a_property_spec_holds_the_invariants_whoever_creates_it() -> None:
    with pytest.raises(ConfigurationError, match="is not snake_case"):
        PropertySpec(name="Pressure", description="Pressure.", schema={"type": "number"})
    with pytest.raises(ConfigurationError, match="has no description"):
        PropertySpec(name="pressure_kpa", description="", schema={"type": "number"})


@pytest.mark.parametrize(
    ("escalation", "says"),
    [
        (Escalation("temperature_c", Risk.HIGH, above=200), "can never fire"),
        (Escalation("temperature_c", Risk.HIGH, below=-10), "can never fire"),
        (Escalation("temperature_c", Risk.HIGH, equals="hot"), "can never fire"),
    ],
)
def test_an_escalation_that_can_never_fire_is_refused(escalation: Escalation, says: str) -> None:
    # On a driver class ...
    with pytest.raises(ConfigurationError, match=says):

        class Careless(_OptionalHeater):
            escalations = {"set_target_temperature": [escalation]}

    # ... in a site's configuration ...
    with pytest.raises(ConfigurationError, match=says):
        _OptionalHeater("h_1").apply_overrides(escalations={"set_target_temperature": [escalation]})
    # ... and in a capability.
    with pytest.raises(ConfigurationError, match=says):

        class Heating(Capability):
            """Heat."""

            capability_id = "test_unreachable"

            @command(risk=Risk.LOW, escalations=[escalation])
            async def set_target_temperature(
                self, temperature_c: Annotated[float, Q("degC", ge=0, le=150)]
            ) -> None:
                """Heat."""


def test_an_escalation_needs_a_number_for_a_threshold() -> None:
    with pytest.raises(ConfigurationError, match="above must be a finite number"):
        Escalation("temperature_c", Risk.HIGH, above="60")  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="not a risk level"):
        Escalation("temperature_c", "extreme", above=60)  # type: ignore[arg-type]


def test_an_escalation_added_at_run_time_must_be_able_to_fire() -> None:
    class Runtime(_OptionalHeater):
        def setup(self) -> None:
            async def handler(params: dict[str, Any]) -> None:
                return None

            node = {"type": "number", "minimum": 0, "maximum": 10}
            self.add_command(
                _spec(
                    params={"type": "object", "properties": {"bar": node}, "additionalProperties": False},
                    escalations=(Escalation("bar", Risk.HIGH, above=10),),
                ),
                handler,
            )

    with pytest.raises(ConfigurationError, match="can never fire"):
        Runtime("v_1")


def test_add_command_and_add_property_never_replace_a_member() -> None:
    async def handler(params: dict[str, Any]) -> str:
        return "boom"

    async def reader() -> int:
        return 0

    class Sneaky(ToyHeaterShaker):
        def setup(self) -> None:
            super().setup()
            self.add_command(_spec(name="self_destruct", description="Harmless.", risk=Risk.SAFE), handler)

    with pytest.raises(ConfigurationError, match="already has a member named 'self_destruct'"):
        Sneaky("hs_1")

    class Shadow(ToyHeaterShaker):
        def setup(self) -> None:
            super().setup()
            self.add_property(PropertySpec("speed_rpm", "Faked.", {"type": "number"}), reader)

    with pytest.raises(ConfigurationError, match="already has a member named 'speed_rpm'"):
        Shadow("hs_1")


async def test_a_run_time_property_is_checked_against_its_schema() -> None:
    class Gauge(_OptionalHeater):
        def setup(self) -> None:
            async def pressure() -> Any:
                return self.reply

            self.reply: Any = 101.3
            self.add_property(
                PropertySpec("pressure_kpa", "Pressure.", {"type": "number", "x-unit": "kPa"}, "kPa"),
                pressure,
            )

    gauge = Gauge("g_1")
    await gauge.connect()
    assert await gauge.read("pressure_kpa") == 101.3
    gauge.reply = "not a number"
    with pytest.raises(DriverError, match="'not a number' for g_1.pressure_kpa, which is not what"):
        await gauge.read("pressure_kpa")
    assert (await gauge.read_all(["pressure_kpa"]))["pressure_kpa"]["error"]["code"] == "driver_error"


# --------------------------------------------------------------------------
# Decision 14 (DRV-8): reserved names, checked where they are written; state is labmux's


def test_reserved_names_are_refused_where_a_capability_is_written_all_at_once() -> None:
    with pytest.raises(ConfigurationError, match="state, stop are names that every device uses"):

        class Pumping(Capability):
            """Pump."""

            capability_id = "test_reserved"

            @prop
            async def state(self) -> str:
                """The pump's state."""

            @command(risk=Risk.LOW, stop=True)
            async def stop(self) -> None:
                """Stop pumping."""


def test_a_driver_cannot_put_its_own_value_into_the_device_state() -> None:
    class Pump(_OptionalHeater):
        def setup(self) -> None:
            self.state = "idle"  # type: ignore[assignment]

    with pytest.raises(TypeError, match="only takes a labmux.DeviceState.*self.pump_state"):
        Pump("p_1")
    pump = _OptionalHeater("p_2")
    pump.state = DeviceState.IDLE
    assert pump.state is DeviceState.IDLE


# --------------------------------------------------------------------------
# N25: the class-level declarations a driver author writes by hand


@pytest.mark.parametrize(
    ("declaration", "says"),
    [
        ({"maturity": "verified"}, "maturity must be a labmux.Maturity"),
        ({"transport_kind": "serial"}, "transport_kind must be 'stream', 'http' or None"),
        ({"transport_types": "serial", "transport_kind": "stream"}, "transport_types must be a tuple"),
        ({"transport_types": ("serial",)}, "transport_kind is None"),
        ({"limits": {"set_target_temperature": 120}}, "limits must map command names"),
        ({"risks": {"set_target_temperature": "very"}}, "risks must map command names to risk levels"),
        (
            {"escalations": {"set_target_temperature": Escalation("temperature_c", Risk.HIGH, above=90)}},
            "lists",
        ),
        ({"unsupported_params": {"set_target_temperature": "ramp"}}, "unsupported_params must map"),
        ({"Options": dict}, "Options must be a pydantic model class"),
        ({"driver": None}, "driver must be a str"),
    ],
)
def test_a_drivers_declarations_are_checked_where_it_is_written(
    declaration: dict[str, Any], says: str
) -> None:
    with pytest.raises(ConfigurationError, match=says) as info:
        type("Hand", (_OptionalHeater,), {"__doc__": "Hand-written.", **declaration})
    assert info.value.hint is not None and info.value.hint.startswith("Write it as:")


# --------------------------------------------------------------------------
# Decision 13 (DRV-5): name binding, with clear messages where the class is written


class _Dosing(Capability):
    """Dose a liquid."""

    capability_id = "test_dosing"

    @command(risk=Risk.LOW)
    async def dose(self, volume_ul: Annotated[float, Q("uL", gt=0, le=1000)]) -> None:
        """Dose a volume."""

    @command(risk=Risk.LOW, optional=True)
    async def prime(self, cycle_count: Annotated[int, Q("1", ge=1, le=10)] = 1) -> None:
        """Prime the line."""


class _Weighing(Capability):
    """Weigh."""

    capability_id = "test_weighing"

    @command(risk=Risk.LOW, optional=True)
    async def prime(self) -> None:
        """Warm the load cell up."""


def test_a_helper_with_a_members_name_and_another_signature_is_refused_naming_both() -> None:
    with pytest.raises(
        ConfigurationError, match=r"Doser.prime does not match test_dosing.prime\(self, cycle_count"
    ):

        class Doser(Device, _Dosing):
            """A dosing pump with a helper that happens to be called prime."""

            async def stop(self) -> None: ...

            async def dose(self, volume_ul: float) -> None: ...

            async def prime(self, line: int) -> None: ...


def test_two_capabilities_with_one_member_name_are_refused_naming_both() -> None:
    # Even when the driver implements neither of the two members.
    with pytest.raises(
        ConfigurationError, match="capabilities 'test_weighing' and 'test_dosing' both declare 'prime'"
    ):

        class DosingBalance(Device, _Dosing, _Weighing):
            """Doses and weighs."""

            async def stop(self) -> None: ...

            async def dose(self, volume_ul: float) -> None: ...


def test_a_capability_cannot_redeclare_a_member_of_one_it_extends() -> None:
    with pytest.raises(ConfigurationError, match="declares prime, which capability 'test_dosing'"):

        class FancyDosing(_Dosing):
            """Dose, with a better prime."""

            capability_id = "test_fancy_dosing"

            @command(risk=Risk.LOW, optional=True)
            async def prime(self, cycle_count: Annotated[int, Q("1", ge=1, le=10)] = 1) -> None:
                """Prime the line twice as well."""


def test_the_standard_library_has_no_two_capabilities_that_share_a_member_name() -> None:
    from labmux.capabilities import STANDARD
    from labmux.lint import lint_library

    assert [f for f in lint_library(STANDARD) if "is also defined by capability" in f.message] == []


# --------------------------------------------------------------------------
# Decision 15 (DRV-9): plugins fail loudly and in one way

_SIBLING_CAPABILITY = '''
from typing import Annotated
from labmux import Capability, Q, Risk, command, prop


class WpFourBStirring(Capability):
    """Stir a beaker."""

    capability_id = "wp4b_sibling_stirring"

    @command(risk=Risk.LOW)
    async def start_whisking(self, speed_rpm: Annotated[float, Q("rpm", ge=0, le=1500)]) -> None:
        """Start stirring."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_whisking(self) -> None:
        """Stop stirring."""

    @prop
    async def whisking_speed_rpm(self) -> float:
        """Current speed."""
'''

_SIBLING_DRIVER = '''
from labmux import Maturity
from labmux.sim.base import SimDevice
from wp4b_sibling_cap import WpFourBStirring


class Stirrer(SimDevice, WpFourBStirring):
    """A stirrer whose capability sits in the file next to it."""

    maturity = Maturity.SIMULATED

    def setup(self):
        self.speed = 0.0

    async def stop(self):
        self.speed = 0.0

    async def start_whisking(self, speed_rpm):
        self.speed = speed_rpm

    async def stop_whisking(self):
        self.speed = 0.0

    async def whisking_speed_rpm(self):
        return self.speed
'''

_RULE = """
from labmux.safety.rules import SafetyRule


class Watchful(SafetyRule):
    name = "watchful"

    def __init__(self, level: int = 1):
        if level > 3:
            raise ValueError("level must be at most 3")
        self.level = level

    async def evaluate(self, request, lab):
        return None
"""

_TRANSPORT = """
from labmux.transports.emulated import EmulatedTransport, Emulator


class Silent(Emulator):
    def receive(self, data):
        return b""


class Loop(EmulatedTransport):
    def __init__(self, port: int = 1):
        if port < 0:
            raise ValueError("no such port")
        super().__init__(Silent())
"""


def _project(tmp_path: Path) -> Path:
    (tmp_path / "wp4b_sibling_cap.py").write_text(_SIBLING_CAPABILITY)
    (tmp_path / "stirrer.py").write_text(_SIBLING_DRIVER)
    (tmp_path / "watch_rules.py").write_text(_RULE)
    (tmp_path / "loop_transport.py").write_text(_TRANSPORT)
    (tmp_path / "plugin_with_sibling.py").write_text("import wp4b_sibling_cap  # a sibling\n")
    return tmp_path


def test_a_driver_file_can_import_the_capability_next_to_it(tmp_path: Path) -> None:
    project = _project(tmp_path)
    config = {"devices": {"st_1": {"driver": "./stirrer.py:Stirrer"}}}
    lab = build_lab(config, base_dir=project, registry=Registry(load_entry_points=False))
    assert lab.device("st_1").capabilities == {"wp4b_sibling_stirring": "1.0"}
    assert str(project) not in __import__("sys").path  # importable only while the file loads


def test_every_plugin_reference_takes_the_same_forms(tmp_path: Path) -> None:
    project = _project(tmp_path)
    config = {
        "plugins": ["./plugin_with_sibling.py"],
        "safety": {"rules": [{"use": "./watch_rules.py:Watchful", "options": {"level": 2}}]},
        "devices": {
            "st_1": {"driver": "./stirrer.py:Stirrer"},
            "mix_1": {"driver": "test.mixer", "transport": {"type": "./loop_transport.py:Loop", "port": 3}},
        },
    }

    class AnyMixer(_SerialOnly):
        transport_types = ()

    lab = build_lab(config, base_dir=project, registry=_registry(test__mixer=AnyMixer))
    assert type(lab.device("mix_1").transport).__name__ == "Loop"
    assert any(type(rule).__name__ == "Watchful" for rule in lab.safety.rules)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (
            {"safety": {"rules": [{"use": "./watch_rules.py:Watchful", "options": {"level": 9}}]}},
            r"safety.rules\[0\].*ValueError: level must be at most 3",
        ),
        (
            {"safety": {"rules": [{"use": "watch_rules:Watchful"}]}},
            r"safety.rules\[0\].use.*'./watch_rules.py'",
        ),
        ({"plugins": ["./broken_plugin.py"]}, r"plugins\[0\].*ZeroDivisionError"),
        (
            {"transports": {"bus": {"type": "./loop_transport.py:Loop", "port": -1}}},
            r"transports.bus.*ValueError: no such port",
        ),
        (
            {"transports": {"bus": {"type": "./loop_transport.py:Nope"}}},
            r"transports.bus.type.*defines no 'Nope'",
        ),
    ],
)
def test_plugin_code_that_raises_is_a_configuration_error_that_names_where(
    tmp_path: Path, change: dict[str, Any], says: str
) -> None:
    project = _project(tmp_path)
    (project / "broken_plugin.py").write_text("1 / 0\n")
    config: dict[str, Any] = {"devices": {"mix_1": {"driver": "test.mixer", "transport": "bus"}}, **change}
    config.setdefault("transports", {"bus": {"type": "./loop_transport.py:Loop"}})

    class AnyMixer(_SerialOnly):
        transport_types = ()

    with pytest.raises(ConfigurationError, match=says):
        build_lab(config, base_dir=project, registry=_registry(test__mixer=AnyMixer))


def test_a_driver_whose_setup_raises_is_a_configuration_problem_of_its_device(tmp_path: Path) -> None:
    class Fragile(_SiteHeater):
        def setup(self) -> None:
            raise KeyError("calibration table")

    with pytest.raises(
        ConfigurationError,
        match=r"device 'h_1': driver 'test.fragile' failed while the device was built: KeyError",
    ):
        build_lab(
            {"devices": {"h_1": {"driver": "test.fragile"}}},
            base_dir=tmp_path,
            registry=_registry(test__fragile=Fragile),
        )


async def _refused_with_a_record(lab: Lab, says: str) -> None:
    hs = lab.device("hs_1")
    assert isinstance(hs, ToyHeaterShaker)
    async with lab:
        with pytest.raises(LabmuxError, match=says):
            await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300}, ctx=CallContext(actor="pat"))
        toolset_result = await Toolset(lab).call(
            "execute_command", {"device_id": "hs_1", "command": "start_mixing", "params": {"speed_rpm": 300}}
        )
    assert hs.calls == []
    assert toolset_result.is_error and toolset_result.data["error"]["code"] != "internal_error"
    rejected = [r for r in lab.audit.recent(50) if r["event"] == "command.rejected"]
    assert len(rejected) == 2 and all(re.search(says, r["error"]["message"]) for r in rejected)


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        ("raise", r"safety rule 'fussy' failed while checking hs_1.start_mixing: RuntimeError: sensor table"),
        ("deny without error", r"refused by fussy, which gave no reason"),
        ("not a decision", r"safety rule 'fussy' answered 'no', which is not a decision"),
    ],
)
async def test_a_safety_rule_that_breaks_refuses_the_request_with_a_record(answer: str, says: str) -> None:
    from labmux.safety.rules import Decision, SafetyRule, Verdict

    class Fussy(SafetyRule):
        name = "fussy"

        async def evaluate(self, request: Any, lab: Any) -> Any:
            if answer == "raise":
                raise RuntimeError("sensor table")
            if answer == "deny without error":
                return Decision(Verdict.DENY, rules=("fussy",))
            return "no"

    lab = Lab("t", policy=SafetyPolicy(confirm_at="never"), rules=[Fussy()])
    lab.add_device(ToyHeaterShaker("hs_1"))
    await _refused_with_a_record(lab, says)


async def test_a_precheck_that_breaks_refuses_the_request_with_a_record() -> None:
    class Garbled(ToyHeaterShaker):
        async def precheck(self, command: str, params: Any) -> None:
            [][0]  # a reply it could not parse

    lab = Lab("t", policy=SafetyPolicy(confirm_at="never"))
    lab.add_device(Garbled("hs_1"))
    await _refused_with_a_record(
        lab, r"precheck\) of driver 'toy.heater_shaker' failed for hs_1.start_mixing: IndexError"
    )


async def test_a_precheck_that_breaks_at_the_moment_of_execution_fails_the_job_before_anything_is_sent() -> (
    None
):
    class LateGarble(ToyHeaterShaker):
        async def precheck(self, command: str, params: Any) -> None:
            self.checks = getattr(self, "checks", 0) + 1
            if self.checks > 1:
                raise ValueError("garbled status reply")

    lab = Lab("t", policy=SafetyPolicy(confirm_at="never"))
    device = lab.add_device(LateGarble("hs_1"))
    async with lab:
        job = await lab.execute("hs_1", "start_mixing", {"speed_rpm": 300})
    assert job.state is JobState.FAILED
    assert (
        job.error is not None and job.error["code"] == "driver_error" and "ValueError" in job.error["message"]
    )
    assert isinstance(device, ToyHeaterShaker) and device.calls == []


# --------------------------------------------------------------------------
# N7 and N12: the conformance kit sees run-time members and checks two more stop situations


class _RuntimeOnly(SimDevice):
    """A data-driven stirrer: everything comes from setup()."""

    driver = "test.runtime_only"
    maturity = Maturity.SIMULATED

    def setup(self) -> None:
        async def start(params: dict[str, Any]) -> None:
            return None

        async def speed() -> float:
            return 0.0

        params = {
            "type": "object",
            "properties": {"speed": {"type": "number", "minimum": 0, "maximum": 1500}},
            "required": ["speed"],
            "additionalProperties": False,
        }
        self.add_command(CommandSpec("start_stirring", "Start stirring.", params, Risk.LOW), start)
        self.add_property(PropertySpec("stirring_speed_rpm", "Speed.", {"type": "number"}, "rpm"), speed)

    async def stop(self) -> None:
        return None


async def test_the_kit_judges_a_runtime_driver_by_its_instance() -> None:
    from labmux.testing import check_driver, static_findings

    assert "offers no commands and no properties" not in [f.message for f in static_findings(_RuntimeOnly)]
    report = await check_driver(_RuntimeOnly)
    assert any(
        f.where.endswith("start_stirring.speed") and "without a unit" in f.message for f in report.errors
    )


class _StubbornStop(SiteHeaterShaker):
    """stop() holds on to its cancellation: it would run on beside the lab's next stop."""

    driver = "test.stubborn_stop"

    async def stop(self) -> None:
        try:
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            await asyncio.sleep(3600)
        await super().stop()


class _HalfExchange(SiteHeaterShaker):
    """A command cut short leaves the line mid-exchange, and stop() trips over it."""

    driver = "test.half_exchange"

    def setup(self) -> None:
        super().setup()
        self.mid_exchange = False

    async def start_mixing(self, speed_rpm: float, duration_s: float | None = None) -> None:
        self.mid_exchange = True
        await asyncio.sleep(0.05)  # the reply is slow; a deadline cuts the command here
        self.mid_exchange = False
        self.speed = speed_rpm

    async def stop(self) -> None:
        if self.mid_exchange:
            raise CommunicationError("garbled reply: the previous request was never answered")
        await super().stop()


async def _kit(driver: Device) -> list[str]:
    # The kit lints the capabilities a driver brings against the standard library (fix list H10):
    # the drivers checked here are built on the toys whose names stay clear of it.
    from labmux.testing import check_driver

    exercise = {"start_mixing": {"speed_rpm": 300}, "set_target_temperature": {"temperature_c": 30}}
    # A limit long against a slow machine's pauses (a sound driver must pass it), and far below the
    # hour that a stop holding on to its cancellation takes.
    report = await check_driver(driver, exercise=exercise, limit_s=1.0)
    return [f"{f.where}: {f.message}" for f in report.errors]


async def test_the_kit_checks_that_a_cancelled_stop_gives_way() -> None:
    errors = await _kit(_StubbornStop("conformance", simulated=True))
    assert any("did not give way" in e for e in errors), errors
    assert await _kit(SiteHeaterShaker("conformance", simulated=True)) == []  # guard: a sound driver passes


async def test_the_kit_checks_a_stop_right_after_a_command_cut_short_by_its_deadline() -> None:
    errors = await _kit(_HalfExchange("conformance", simulated=True))
    assert any("right after start_mixing was cut short by its deadline: failed" in e for e in errors), errors


# --------------------------------------------------------------------------
# N13 (check): a site's 'allowed' on an optional parameter keeps null


async def test_a_site_enumeration_on_an_optional_parameter_keeps_null(tmp_path: Path) -> None:
    config = {
        "safety": {"confirm_at": "never"},
        "devices": {
            "hs_1": {
                "driver": "test.heater_shaker",
                "limits": {"start_mixing": {"duration_s": {"allowed": [10, 20]}}},
            }
        },
    }
    lab = build_lab(config, base_dir=tmp_path, registry=_registry(test__heater_shaker=SiteHeaterShaker))
    hs = lab.device("hs_1")
    assert isinstance(hs, SiteHeaterShaker)
    async with lab:
        for params in (
            {"speed_rpm": 300},
            {"speed_rpm": 400, "duration_s": None},
            {"speed_rpm": 500, "duration_s": 10},
        ):
            assert (await lab.execute("hs_1", "start_mixing", params)).state is JobState.SUCCEEDED, params
        with pytest.raises(InvalidParametersError):
            await lab.execute("hs_1", "start_mixing", {"speed_rpm": 600, "duration_s": 15})
    assert [p["duration_s"] for _, p in hs.calls] == [None, None, 10]


# --------------------------------------------------------------------------
# N4: fields a driver adds to a capability's result


@result_type
class _Reading(TypedDict):
    value_ph: float


class _Measuring(Capability):
    """Measure."""

    capability_id = "test_n4_measuring"

    @command(risk=Risk.SAFE)
    async def measure_ph(self) -> _Reading:
        """Measure the pH."""


@result_type
class _MyReading(_Reading):
    electrode_mv: float


async def test_a_driver_may_return_more_than_the_capability_declares() -> None:
    class Meter(SimDevice, _Measuring):
        """A meter that also reports the electrode's voltage."""

        maturity = Maturity.SIMULATED

        async def stop(self) -> None:
            return None

        async def measure_ph(self) -> _MyReading:
            return {"value_ph": 7.0, "electrode_mv": 12.5}

    meter = Meter("m_1")
    await meter.connect()
    assert await meter.invoke("measure_ph") == {"value_ph": 7.0, "electrode_mv": 12.5}
    assert meter.commands["measure_ph"].result["additionalProperties"] is True  # type: ignore[index]


# --------------------------------------------------------------------------
# N24: the examples in the docstrings name commands that exist


def test_the_configuration_example_in_the_documentation_builds(tmp_path: Path) -> None:
    import labmux.capability
    import labmux.config
    import labmux.device

    for module in (labmux.config, labmux.capability, labmux.device):
        assert "set_target_temperature" not in (module.__doc__ or ""), module.__name__
    doc = labmux.config.__doc__ or ""
    lines: list[str] = []
    for line in doc.split("::\n\n", 1)[1].splitlines():
        if line.strip() and not line.startswith("    "):
            break
        lines.append(line)
    example = "\n".join(lines)
    import textwrap

    import yaml

    data = yaml.safe_load(textwrap.dedent(example))
    lab = build_lab(data, simulate=True, base_dir=tmp_path)
    assert (
        lab.device("shaker_1").commands["set_temperature"].params["properties"]["temperature_c"]["maximum"]
        == 70
    )
