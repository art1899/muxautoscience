"""The Device base class: a uniform, self-describing object."""

from __future__ import annotations

import pytest

from labmux import Device, Escalation, Risk, command
from labmux.errors import (
    ConfigurationError,
    DeviceNotConnectedError,
    InvalidParametersError,
    UnknownCommandError,
    UnknownPropertyError,
)
from labmux.model import DeviceState
from labmux.transports import EmulatedTransport, ScriptedEmulator
from toys import Thermal, ToyHeaterShaker, ToyScale

pytestmark = pytest.mark.anyio


def test_device_ids_are_validated() -> None:
    for bad in ("", "Shaker", "1st", "has space", "x" * 40, "dash-ed"):
        with pytest.raises(ConfigurationError, match="invalid device id"):
            ToyScale(bad)


def test_descriptor_is_complete_and_json_ready() -> None:
    device = ToyHeaterShaker("hs_1", name="Heater-shaker", notes="plate loaded")
    d = device.descriptor().to_dict()
    assert d["labmux"] == "1"
    assert d["id"] == "hs_1"
    assert d["driver"] == "toy.heater_shaker"
    assert d["maturity"] == "verified"
    assert d["capabilities"] == {"toy_thermal": "1.0", "toy_mixer": "1.0"}
    assert d["notes"] == "plate loaded"
    assert d["commands"]["self_destruct"]["risk"] == "high"
    assert d["properties"]["temperature_c"]["unit"] == "degC"
    import json

    json.dumps(d)  # must be serialisable as is


def test_driver_limits_narrow_the_schema() -> None:
    device = ToyHeaterShaker("hs_1")
    schema = device.commands["set_target_temperature"].params
    assert schema["properties"]["temperature_c"]["maximum"] == 120  # capability says 150


def test_site_overrides_only_tighten() -> None:
    device = ToyHeaterShaker("hs_1")
    # A limit that would loosen is an error that states both bounds (WP4b, DRV-12).
    with pytest.raises(ConfigurationError, match="min -5 is wider than the device allows \\(min 0\\)"):
        device.apply_overrides(limits={"set_target_temperature": {"temperature_c": {"max": 60, "min": -5}}})
    warnings = device.apply_overrides(
        limits={"set_target_temperature": {"temperature_c": {"max": 60, "min": 5}}},
        risks={"start_mixing": "high"},
        escalations={"start_mixing": [Escalation("speed_rpm", Risk.HIGH, above=1500, reason="fast")]},
    )
    schema = device.commands["set_target_temperature"].params
    assert schema["properties"]["temperature_c"]["maximum"] == 60
    assert schema["properties"]["temperature_c"]["minimum"] == 5
    assert warnings == []
    assert device.commands["start_mixing"].risk is Risk.HIGH
    with pytest.raises(InvalidParametersError, match="above the maximum of 60 degC"):
        device.resolve("set_target_temperature", {"temperature_c": 61})


def test_risk_cannot_be_lowered() -> None:
    device = ToyHeaterShaker("hs_1")
    with pytest.raises(ConfigurationError, match="cannot lower the risk"):
        device.apply_overrides(risks={"self_destruct": "low"})


def test_overrides_for_unknown_commands_are_errors() -> None:
    device = ToyHeaterShaker("hs_1")
    with pytest.raises(ConfigurationError, match="no command 'set_temp'"):
        device.apply_overrides(limits={"set_temp": {"temperature_c": {"max": 1}}})
    with pytest.raises(ConfigurationError, match="unknown parameter"):
        device.apply_overrides(limits={"start_mixing": {"rpm": {"max": 1}}})


def test_resolve_fills_defaults_and_explains_errors() -> None:
    device = ToyHeaterShaker("hs_1")
    assert device.resolve("start_mixing", {"speed_rpm": 300}) == {"speed_rpm": 300, "duration_s": None}
    with pytest.raises(InvalidParametersError) as info:
        device.resolve("start_mixing", {"speed": 300})
    message = str(info.value)
    assert "did you mean 'speed_rpm'" in message
    assert info.value.details is not None
    assert info.value.details["schema"]["properties"]["speed_rpm"]["maximum"] == 2000
    with pytest.raises(InvalidParametersError, match="below the minimum of 100 rpm"):
        device.resolve("start_mixing", {"speed_rpm": 5})
    with pytest.raises(InvalidParametersError, match="wrong type; expected number"):
        device.resolve("start_mixing", {"speed_rpm": "fast"})


def test_unknown_names_come_with_suggestions() -> None:
    device = ToyHeaterShaker("hs_1")
    with pytest.raises(UnknownCommandError) as info:
        device.command_spec("start_mixin")
    assert "start_mixing" in (info.value.hint or "")
    with pytest.raises(UnknownCommandError) as info:
        device.command_spec("temperature_c")
    assert "is a property" in (info.value.hint or "")
    with pytest.raises(UnknownPropertyError) as info2:
        device.property_spec("temp_c")
    assert "temperature_c" in (info2.value.hint or "")


async def test_invoke_and_read_by_name() -> None:
    device = ToyHeaterShaker("hs_1")
    with pytest.raises(DeviceNotConnectedError):
        await device.invoke("stop_mixing")
    await device.connect()
    assert device.state is DeviceState.IDLE
    assert device.identity == {"serial": "TOY-0001"}
    assert await device.invoke("describe_program", {"program": 3}) == {"program": 3, "steps": 5}
    await device.invoke("set_target_temperature", {"temperature_c": 40})
    assert await device.read("temperature_c") == 40
    values = await device.read_all()
    assert values["temperature_c"] == {"value": 40.0, "unit": "degC"}
    assert values["lid_closed"] == {"value": True}
    await device.disconnect()
    assert device.state is DeviceState.DISCONNECTED


async def test_read_all_tolerates_a_failing_property() -> None:
    scale = ToyScale("scale_1")
    await scale.connect()
    scale.broken = True
    values = await scale.read_all()
    assert values["mass_g"]["error"]["code"] == "device_error"


def test_a_driver_with_actions_must_define_stop() -> None:
    class NoStop(Device, Thermal):
        """Forgot stop()."""

        async def set_target_temperature(self, temperature_c: float) -> None: ...

        async def stop_heating(self) -> None: ...

        async def temperature_c(self) -> float:
            return 0.0

        async def target_temperature_c(self) -> float | None:
            return None

    with pytest.raises(ConfigurationError, match="does not define stop"):
        NoStop("x")


def test_reserved_names_cannot_be_commands() -> None:
    # Checked where the class is written (WP4b, DRV-8).
    with pytest.raises(ConfigurationError, match="connect is a name that every device uses for itself"):

        class Clash(Device):
            """Uses a name the base class owns."""

            async def stop(self) -> None: ...

            @command(risk=Risk.LOW)
            async def connect(self) -> None:  # type: ignore[override]
                """Clash."""


def test_transport_kind_is_checked() -> None:
    class Streamy(Device):
        """Needs a stream."""

        transport_kind = "stream"

    with pytest.raises(ConfigurationError, match="needs a 'stream' transport"):
        Streamy("x")
    device = Streamy("x", transport=EmulatedTransport(ScriptedEmulator({})))
    assert device.simulated is True


async def test_run_time_commands_and_properties() -> None:
    from labmux.model import CommandSpec, PropertySpec
    from labmux.schema import empty_params_schema

    class Dynamic(Device):
        """Built at run time."""

        def setup(self) -> None:
            self.count = 0

            async def bump(params: dict[str, object]) -> int:
                self.count += 1
                return self.count

            async def read_count() -> int:
                return self.count

            self.add_capability("toy_counter")
            self.add_command(
                CommandSpec(name="bump", description="Add one.", params=empty_params_schema(), risk=Risk.LOW),
                bump,
            )
            self.add_property(
                PropertySpec(name="count", description="The count.", schema={"type": "integer"}), read_count
            )

        async def stop(self) -> None: ...

    device = Dynamic("dyn")
    await device.connect()
    assert await device.invoke("bump") == 1
    assert await device.read("count") == 1
    assert device.capabilities == {"toy_counter": "1.0"}


async def test_non_finite_numbers_never_reach_the_device() -> None:
    device = ToyHeaterShaker("hs_1")
    await device.connect()
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(InvalidParametersError, match="not a finite number"):
            device.resolve("set_target_temperature", {"temperature_c": bad})
        with pytest.raises(InvalidParametersError, match="not a finite number"):
            await device.invoke("start_mixing", {"speed_rpm": 300, "duration_s": bad})
    assert device.calls == []


async def test_non_finite_readings_become_null() -> None:
    import json

    device = ToyHeaterShaker("hs_1")
    await device.connect()
    device.temperature = float("nan")
    assert await device.read("temperature_c") is None
    values = await device.read_all(["temperature_c"])
    assert json.loads(json.dumps(values, allow_nan=False)) == {
        "temperature_c": {"value": None, "unit": "degC"}
    }
