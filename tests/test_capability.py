"""The capability model: signatures become schemas, and contracts are enforced."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel

from labmux import Capability, Device, Q, Risk, command, prop
from labmux.capability import capability_spec, class_interface
from labmux.errors import ConfigurationError, NotSupportedError
from toys import Mixer, Thermal, ToyHeaterShaker

pytestmark = pytest.mark.anyio


def test_capability_spec_lists_members_and_required() -> None:
    spec = capability_spec(Thermal)
    assert spec.id == "toy_thermal"
    assert spec.version == "1.0"
    assert set(spec.commands) == {"set_target_temperature", "stop_heating", "calibrate"}
    assert set(spec.properties) == {"temperature_c", "target_temperature_c"}
    assert "calibrate" not in spec.required
    assert "set_target_temperature" in spec.required


def test_signature_becomes_json_schema_with_units() -> None:
    cmd = capability_spec(Thermal).commands["set_target_temperature"]
    assert cmd.params == {
        "type": "object",
        "properties": {
            "temperature_c": {
                "type": "number",
                "minimum": 0,
                "maximum": 150,
                "x-unit": "degC",
                "description": "Target temperature. [degC]",
            }
        },
        "required": ["temperature_c"],
        "additionalProperties": False,
    }
    assert cmd.risk is Risk.LOW
    assert cmd.capability == "toy_thermal"
    assert cmd.units() == {"temperature_c": "degC"}


def test_optional_parameters_and_defaults() -> None:
    cmd = capability_spec(Mixer).commands["start_mixing"]
    assert cmd.params["required"] == ["speed_rpm"]
    duration = cmd.params["properties"]["duration_s"]
    assert duration["default"] is None
    assert cmd.units() == {"speed_rpm": "rpm", "duration_s": "s"}


def test_property_unit_inferred_from_name_or_given() -> None:
    props = capability_spec(Thermal).properties
    assert props["temperature_c"].unit == "degC"
    assert capability_spec(Mixer).properties["speed_rpm"].unit == "rpm"
    assert capability_spec(Mixer).properties["lid_closed"].unit is None


def test_effective_risk_escalates_with_parameters() -> None:
    cmd = capability_spec(Thermal).commands["set_target_temperature"]
    assert cmd.effective_risk({"temperature_c": 37}) == (Risk.LOW, [])
    risk, reasons = cmd.effective_risk({"temperature_c": 95})
    assert risk is Risk.HIGH
    assert reasons == ["scalding hazard above 90 degC"]


def test_device_class_collects_capabilities_and_extensions() -> None:
    iface = class_interface(ToyHeaterShaker)
    assert set(iface.capabilities) == {"toy_thermal", "toy_mixer"}
    assert "calibrate" not in iface.commands  # optional and not implemented
    assert iface.commands["self_destruct"].spec.capability is None
    assert iface.properties["firmware"].spec.capability is None


async def test_unimplemented_optional_member_raises_not_supported() -> None:
    device = ToyHeaterShaker("hs")
    with pytest.raises(NotSupportedError, match="toy_thermal.calibrate"):
        await device.calibrate()


def test_missing_required_member_is_rejected() -> None:
    # Checked where the class is written (WP4b) - for a driver, a class that names itself one.
    with pytest.raises(ConfigurationError, match="does not implement.*stop_heating"):

        class Incomplete(Device, Thermal):
            """Forgot most of it."""

            driver = "test.incomplete"

            async def stop(self) -> None: ...

            async def set_target_temperature(self, temperature_c: float) -> None: ...

    # A class without a driver name of its own is a base (fix list H4): no device is made from it.
    class IncompleteBase(Device, Thermal):
        """Leaves most of it to its subclasses."""

        async def stop(self) -> None: ...

        async def set_target_temperature(self, temperature_c: float) -> None: ...

    with pytest.raises(ConfigurationError, match="does not implement.*stop_heating"):
        IncompleteBase("hs")


def test_signature_mismatch_is_rejected() -> None:
    # Checked where the class is written, naming the method and the member (WP4b, DRV-5).
    with pytest.raises(ConfigurationError, match="Wrong.set_target_temperature does not match toy_thermal"):

        class Wrong(Device, Thermal):
            """Renamed a parameter."""

            async def stop(self) -> None: ...

            async def set_target_temperature(self, celsius: float) -> None: ...

            async def stop_heating(self) -> None: ...

            async def temperature_c(self) -> float:
                return 0.0

            async def target_temperature_c(self) -> float | None:
                return None


def test_redecorating_a_capability_member_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="remove the @command"):

        class Redecorated(Device, Thermal):
            """Tried to lower the risk by re-declaring the command."""

            async def stop(self) -> None: ...

            @command(risk=Risk.SAFE)
            async def set_target_temperature(self, temperature_c: float) -> None:
                """Sneaky."""

            async def stop_heating(self) -> None: ...

            async def temperature_c(self) -> float:
                return 0.0

            async def target_temperature_c(self) -> float | None:
                return None


def test_commands_need_docstrings_and_type_hints() -> None:
    with pytest.raises(ConfigurationError, match="no docstring"):

        class NoDoc(Capability):
            """A capability."""

            capability_id = "toy_nodoc"

            @command(risk=Risk.LOW)
            async def act(self) -> None: ...

        capability_spec(NoDoc)

    with pytest.raises(ConfigurationError, match="needs a type hint"):

        class NoHint(Capability):
            """A capability."""

            capability_id = "toy_nohint"

            @command(risk=Risk.LOW)
            async def act(self, amount) -> None:  # type: ignore[no-untyped-def]
                """Act."""


def test_risk_is_mandatory_and_commands_must_be_async() -> None:
    with pytest.raises(TypeError):
        command()  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="async def"):

        @command(risk=Risk.LOW)
        def not_async(self) -> None:  # type: ignore[no-untyped-def]
            """Nope."""


def test_capability_id_must_be_snake_case() -> None:
    with pytest.raises(ConfigurationError, match="snake_case"):

        class Bad(Capability):
            """Bad id."""

            capability_id = "Bad-Id"


def test_two_capabilities_cannot_claim_one_name() -> None:
    class A(Capability):
        """A."""

        capability_id = "toy_a"

        @command(risk=Risk.LOW)
        async def go(self) -> None:
            """Go."""

    class B(Capability):
        """B."""

        capability_id = "toy_b"

        @command(risk=Risk.LOW)
        async def go(self) -> None:
            """Go."""

    # Named both capabilities, where the class is written (WP4b, DRV-5).
    with pytest.raises(ConfigurationError, match="capabilities 'toy_b' and 'toy_a' both declare 'go'"):

        class Both(Device, A, B):
            """Both."""

            async def stop(self) -> None: ...

            async def go(self) -> None: ...


class Well(BaseModel):
    plate: str
    well: Annotated[str, Q(description="Well name such as A1.")]


def test_rich_parameter_types_are_inlined() -> None:
    class Pipetting(Capability):
        """Move liquid."""

        capability_id = "toy_pipetting"

        @command(risk=Risk.MODERATE)
        async def transfer(
            self,
            source: Well,
            targets: list[Well],
            volume_ul: Annotated[float, Q(gt=0, le=1000)],
            mode: Literal["single", "multi"] = "single",
        ) -> dict[str, Any]:
            """Transfer liquid from one well to others."""

    params = capability_spec(Pipetting).commands["transfer"].params
    assert "$defs" not in params
    assert "$ref" not in str(params)
    assert params["properties"]["targets"]["items"]["properties"]["well"]["type"] == "string"
    assert params["properties"]["mode"]["enum"] == ["single", "multi"]
    assert params["properties"]["volume_ul"]["x-unit"] == "uL"


def test_props_take_no_parameters() -> None:
    with pytest.raises(TypeError, match="no parameters"):

        @prop
        async def reading(self, channel: int) -> float:  # type: ignore[no-untyped-def]
            """Nope."""
