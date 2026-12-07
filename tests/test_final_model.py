"""Regression tests for the final fix round of the core's model half.

Each test names the entry of the fix list it covers (M1-M10 from the whole-repository review, MB1-MB8
from the documentation writers, H1-H10 queued earlier).  They test through the public API: ``Device``,
``labmux.config``, ``labmux.lint``, ``labmux.testing``, ``labmux.registry`` and ``Lab``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from typing import Annotated, Any

import pytest

from labmux import Capability, Device, Maturity, Q, Risk, command, prop
from labmux.capabilities import STANDARD
from labmux.config import build_lab, load_config
from labmux.errors import ConfigurationError, IdentityMismatchError
from labmux.lint import lint_capability
from labmux.registry import Registry
from labmux.sim.base import SimDevice
from labmux.transports.base import BaseTransport
from labmux.transports.emulated import EmulatedTransport, Emulator
from labmux.transports.tcp import TcpTransport
from toys import SiteScale, SiteThermal

pytestmark = pytest.mark.anyio


def _write(tmp_path: Path, text: str, name: str = "lab.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# M1: a key written twice in lab.yaml is refused


def test_m1_a_second_safety_block_is_refused_with_both_lines(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "labmux: 1\n"
        "safety:\n"
        "  confirm_at: low\n"
        "  deny:\n"
        "    - {device: hotplate, command: set_temperature, reason: solvents}\n"
        "devices:\n"
        "  hotplate: {driver: sim.hotplate_stirrer}\n"
        "safety:\n"
        "  rules: []\n",
    )
    with pytest.raises(ConfigurationError) as caught:
        load_config(path)
    message = caught.value.message
    assert "line 8: the key 'safety' appears twice at the top level (first on line 2)" in message
    assert "silently replace the first" in message
    assert caught.value.hint
    with pytest.raises(ConfigurationError, match="appears twice"):
        build_lab(path)


def test_m1_a_second_limits_inside_a_device_is_refused(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "devices:\n"
        "  heater_shaker:\n"
        "    driver: sim.heater_shaker\n"
        "    limits: {set_temperature: {temperature_c: {max: 45}}}\n"
        "    notes: bench 2\n"
        "    limits: {start_shaking: {speed_rpm: {max: 1500}}}\n",
    )
    with pytest.raises(
        ConfigurationError,
        match=r"line 6: the key 'limits' appears twice in section "
        r"devices\.heater_shaker \(first on line 4\)",
    ):
        load_config(path)


def test_m1_a_device_id_written_twice_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, "devices:\n  a: {driver: sim.balance}\n  a: {driver: sim.hotplate_stirrer}\n")
    with pytest.raises(ConfigurationError, match=r"line 3: the key 'a' appears twice in section devices"):
        load_config(path)


def test_m1_keys_that_yaml_reads_as_the_same_are_refused(tmp_path: Path) -> None:
    # Inside a list entry, and spelled differently: 'yes' and 'true' are one key to YAML.
    path = _write(
        tmp_path,
        "safety:\n  allow:\n    - device: a\n      command: b\n      device: c\n"
        "transports:\n  bus: {type: tcp, yes: 1, true: 2}\n",
    )
    with pytest.raises(ConfigurationError) as caught:
        load_config(path)
    assert "line 5: the key 'device' appears twice in section safety.allow[0]" in caught.value.message
    assert (
        "the keys 'yes' and 'true' in section transports.bus are the same key to YAML" in caught.value.message
    )


def test_m1_a_merge_key_overridden_on_purpose_is_still_accepted(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "devices:\n  a:\n    <<: {driver: sim.balance, notes: from the merge}\n    notes: written out\n",
    )
    config, _ = load_config(path)
    assert config.devices["a"].notes == "written out"


def test_m1_the_same_file_without_the_repetition_still_loads(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "safety:\n  confirm_at: low\n  rules: []\ndevices:\n  hotplate: {driver: sim.hotplate_stirrer}\n",
    )
    config, _ = load_config(path)
    assert config.safety.confirm_at is not None and config.safety.confirm_at.label == "low"


# --------------------------------------------------------------------------
# M8: configuration errors in labmux's words, with did-you-mean, file and line


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "devices:\n  balance: {driver: sim.balance, simulated: true}\n",
            "devices.balance.simulated: unknown key (did you mean 'simulate'?)",
        ),
        ("device:\n  balance: {driver: sim.balance}\n", "device: unknown key (did you mean 'devices'?)"),
        ("devices:\n  bal: {drivr: sim.balance}\n", "devices.bal.driver: is missing; it is required"),
        (
            "devices:\n  bal: {drivr: sim.balance}\n",
            "devices.bal.drivr: unknown key (did you mean 'driver'?)",
        ),
        (
            "safety: {suprvise_experimental: false}\n",
            "safety.suprvise_experimental: unknown key (did you mean 'supervise_experimental'?)",
        ),
        (
            "safety:\n  allow:\n    - {devcie: a}\n",
            "safety.allow.0.devcie: unknown key (did you mean 'device'?)",
        ),
    ],
)
def test_m8_unknown_and_missing_keys_are_named_with_a_suggestion(
    tmp_path: Path, text: str, expected: str
) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_config(_write(tmp_path, text))
    assert expected in caught.value.message
    assert "Extra inputs" not in caught.value.message and "Field required" not in caught.value.message
    assert caught.value.hint is not None and "labmux spec" in caught.value.hint


@pytest.mark.parametrize(
    ("text", "where"),
    [("lab:\n  name: x\n devices:\n  a: 1\n", "line 3, column 2"), ("lab:\n\tname: x\n", "line 2, column 1")],
)
def test_m8_yaml_errors_name_the_file_and_the_line_and_explain(tmp_path: Path, text: str, where: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_config(_write(tmp_path, text, "indent.yaml"))
    assert caught.value.message.startswith(f"{tmp_path / 'indent.yaml'}: {where}: not valid YAML")
    assert "<unicode string>" not in caught.value.message
    assert caught.value.hint is not None and "tabs" in caught.value.hint


def test_m8_values_yaml_cannot_read_and_self_referring_aliases_are_configuration_errors(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigurationError, match="a value cannot be read"):
        load_config(_write(tmp_path, "lab: {name: 2024-13-45}\n"))
    with pytest.raises(ConfigurationError, match="refers to a section that contains it"):
        load_config(_write(tmp_path, "lab: &a\n  name: x\n  description: *a\n"))


def test_m8_driver_options_are_explained_with_the_options_own_keys(tmp_path: Path) -> None:
    path = _write(tmp_path, "devices:\n  hs:\n    driver: sim.heater_shaker\n    options: {time_scal: 10}\n")
    with pytest.raises(ConfigurationError) as caught:
        build_lab(path)
    assert "unknown option 'time_scal' (did you mean 'time_scale'?)" in caught.value.message
    assert "Extra inputs" not in caught.value.message


# --------------------------------------------------------------------------
# H7: a driver class cannot declare itself simulated


class _Echo(Emulator):
    def receive(self, data: bytes) -> bytes:
        return data


class _RealProbe(Device, SiteScale):
    """A balance that talks over a stream (the reviewer's SimClaim stood on a driver like this)."""

    driver = "test.final_real_probe"
    transport_kind = "stream"
    maturity = Maturity.VERIFIED

    @classmethod
    def simulator(cls, options: Any) -> BaseTransport | None:
        return EmulatedTransport(_Echo())

    async def stop(self) -> None:
        return None

    async def weigh(self) -> dict[str, Any]:
        return {"mass_g": 1.0}

    async def tare_scale(self) -> None:
        return None

    async def mass_g(self) -> float:
        return 1.0


def _registry(*drivers: type[Device]) -> Registry:
    reg = Registry(load_entry_points=False)
    for cls in drivers:
        reg.register("drivers", cls.driver, cls)
    return reg


def test_h7_the_reviewers_driver_that_claims_simulated_is_refused_at_its_class_statement() -> None:
    with pytest.raises(ConfigurationError) as caught:

        class SimClaim(_RealProbe):
            """The real driver with the simulators' maturity value."""

            driver = "test.final_simclaim"
            maturity = Maturity.SIMULATED

    assert "maturity SIMULATED is reserved for simulators" in caught.value.message
    assert caught.value.hint is not None and "Maturity.EXPERIMENTAL" in caught.value.hint


def test_h7_a_driver_without_a_transport_that_is_no_simdevice_cannot_claim_simulated_either() -> None:
    with pytest.raises(ConfigurationError, match="reserved for simulators"):

        class SdkClaim(Device):
            """Wraps a vendor SDK, which reaches the instrument without a labmux transport."""

            maturity = Maturity.SIMULATED

    # Nor can a simulator be given a transport.
    with pytest.raises(ConfigurationError, match="reserved for simulators"):

        class WiredSim(SimDevice):
            """A simulator wired to a transport."""

            transport_kind = "stream"


def test_h7_a_simdevice_is_simulated() -> None:
    from labmux.sim.instruments import SimHeaterShaker

    assert SimHeaterShaker("hs").simulated


async def test_h7_simulated_is_how_the_device_was_built_never_what_its_class_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reg = _registry(_RealProbe)
    tcp = {"type": "tcp", "host": "127.0.0.1", "port": 9}
    real = build_lab({"devices": {"b": {"driver": "test.final_real_probe", "transport": tcp}}}, registry=reg)
    assert not real.device("b").simulated and not real.simulated
    sim = build_lab({"devices": {"b": {"driver": "test.final_real_probe", "simulate": True}}}, registry=reg)
    assert sim.device("b").simulated and sim.device("b").stands_in_for() == {
        "driver": "test.final_real_probe",
        "maturity": "verified",
        "by": "emulator",
    }
    # A class attribute changed after the class statement changes nothing either.
    monkeypatch.setattr(_RealProbe, "maturity", Maturity.SIMULATED)
    again = build_lab({"devices": {"b": {"driver": "test.final_real_probe", "transport": tcp}}}, registry=reg)
    assert not again.device("b").simulated and not again.simulated
    with pytest.raises(IdentityMismatchError):
        again.device("b").expect_identity = {"serial": "B1"}
        again.device("b").check_identity({"serial": "X9"})


def test_h7_a_device_on_a_real_transport_cannot_be_built_as_simulated() -> None:
    with pytest.raises(ConfigurationError, match="cannot be simulated on transport TcpTransport"):
        _RealProbe("b", transport=TcpTransport(host="127.0.0.1", port=9), simulated=True)


def test_h7_a_simulator_that_returns_a_real_transport_is_refused() -> None:
    class Liar(_RealProbe):
        """Its simulator() reaches the instrument."""

        driver = "test.final_liar"

        @classmethod
        def simulator(cls, options: Any) -> BaseTransport | None:
            return TcpTransport(host="127.0.0.1", port=9)

    with pytest.raises(ConfigurationError, match="not a simulated transport"):
        build_lab(
            {"devices": {"b": {"driver": "test.final_liar", "simulate": True}}}, registry=_registry(Liar)
        )
    assert check_and_report(Liar)


def check_and_report(cls: type[Device]) -> bool:
    """The conformance kit refuses to build it as well (it would send commands to the instrument)."""
    import asyncio

    from labmux.testing import check_driver

    report = asyncio.run(check_driver(cls))
    return not report.ok and any("cannot be simulated" in f.message for f in report.errors)


# --------------------------------------------------------------------------
# M2: lint_capability(cap, library=STANDARD) finds names it shares with the standard library


class _Collide(Capability):
    """Reports a temperature, under the name temperature_sensing uses."""

    capability_id = "acme_collide"

    @prop
    async def temperature_c(self) -> float:
        """Temperature of something else."""


class _Collide2(Capability):
    """Declares set_temperature with another meaning and a lower risk."""

    capability_id = "acme_collide2"

    @command(risk=Risk.SAFE)
    async def set_temperature(
        self, temperature_c: Annotated[float, Q("degC", ge=0, le=5000, description="Display unit.")]
    ) -> dict[str, Any]:
        """Set the display's temperature."""


def test_m2_a_member_that_a_standard_capability_defines_is_an_error() -> None:
    first = [str(f) for f in lint_capability(_Collide, library=STANDARD)]
    assert first == [
        "error: acme_collide.temperature_c: is also defined by capability 'temperature_sensing'; "
        "a device offering both could not tell them apart"
    ]
    second = [str(f) for f in lint_capability(_Collide2, library=STANDARD) if f.level == "error"]
    assert second == [
        "error: acme_collide2.set_temperature: is also defined by capability 'temperature_control'; "
        "a device offering both could not tell them apart"
    ]

    # A capability that reuses a standard capability's id is reported against itself too.
    class Clone(Capability):
        """Weighs."""

        capability_id = "weighing"

        @command(risk=Risk.LOW)
        async def tare_now(self) -> None:
            """Tare now."""

    assert any(
        f.where == "weighing" and "defined twice" in f.message
        for f in lint_capability(Clone, library=STANDARD)
    )
    # The standard library itself stays clean, each capability against the others.
    assert all(lint_capability(cap, library=STANDARD) == [] for cap in STANDARD)


# --------------------------------------------------------------------------
# H10 / M4: a lab built from a configuration, and labmux check --driver, lint plugin capabilities


class _CollideHeater(Device, _Collide2):
    """A heater whose set_temperature is declared safe (the reviewer's probe)."""

    driver = "test.final_collide_heater"
    self_simulating = True

    async def set_temperature(self, temperature_c: float) -> dict[str, Any]:
        return {"set_c": temperature_c}

    async def stop(self) -> None:
        return None


class _Osmo(Capability):
    """Measures osmolality (a capability of a plugin)."""

    capability_id = "acme_osmo"

    @prop
    async def osmometry_level(self) -> float:
        """The level, with no unit."""

    @command(risk=Risk.MODERATE, long_running=True)
    async def start_freezing(self) -> None:
        """Start freezing the sample."""


class _OsmoDriver(Device, _Osmo):
    """An osmometer."""

    driver = "test.final_osmo"
    self_simulating = True

    async def osmometry_level(self) -> float:
        return 1.0

    async def start_freezing(self) -> None:
        return None

    async def stop(self) -> None:
        return None


def test_h10_a_capability_that_takes_a_standard_name_refuses_the_lab() -> None:
    reg = _registry(_CollideHeater, SimProbe)
    with pytest.raises(ConfigurationError) as caught:
        build_lab(
            {
                "devices": {
                    "h": {"driver": "test.final_collide_heater"},
                    "p": {"driver": "test.final_sim_probe"},
                }
            },
            registry=reg,
        )
    message = caught.value.message
    assert (
        "device 'h': driver 'test.final_collide_heater' implements a capability that breaks the rules"
        in message
    )
    assert "acme_collide2.set_temperature: is also defined by capability 'temperature_control'" in message
    assert "device 'p'" not in message  # only the device that has it


def test_h10_m4_a_number_without_a_unit_and_a_start_without_a_stop_refuse_the_lab() -> None:
    with pytest.raises(ConfigurationError) as caught:
        build_lab({"devices": {"o": {"driver": "test.final_osmo"}}}, registry=_registry(_OsmoDriver))
    message = caught.value.message
    assert "acme_osmo.osmometry_level: is a number without a unit" in message
    assert "start_freezing start(s) something but the capability has no stop command" in message


def test_h10_lint_warnings_of_a_plugin_capability_become_lab_warnings() -> None:
    lab = build_lab({"devices": {"p": {"driver": "test.final_sim_probe"}}}, registry=_registry(SimProbe))
    assert any(
        w.startswith("capability lint: warning: acme_probe.probe_now.depth_mm: has no description")
        for w in lab.warnings
    ), lab.warnings


async def test_m4_check_driver_reports_the_errors_of_the_capabilities_it_brings() -> None:
    from labmux.testing import check_driver, static_findings

    found = [str(f) for f in static_findings(_OsmoDriver)]
    assert (
        "error: acme_osmo.osmometry_level: is a number without a unit; use a unit suffix or @prop(unit=...)"
        in found
    )
    report = await check_driver(_CollideHeater)
    assert not report.ok
    assert any("acme_collide2.set_temperature: is also defined by" in str(f) for f in report.errors)


class _Probe(Capability):
    """Probes a sample."""

    capability_id = "acme_probe"

    @command(risk=Risk.LOW)
    async def probe_now(self, depth_mm: Annotated[float, Q("mm", ge=0, le=10)] = 1.0) -> None:
        """Lower the probe."""


class SimProbe(SimDevice, _Probe):
    """A simulated probe."""

    driver = "test.final_sim_probe"

    async def probe_now(self, depth_mm: float = 1.0) -> None:
        return None


# --------------------------------------------------------------------------
# M3: a site limit on one of two alternative parameters must bound the run, or be refused


def test_m3_a_limit_on_one_alternative_of_a_spin_is_refused_with_the_other_named() -> None:
    config = {
        "devices": {
            "centrifuge": {"driver": "sim.centrifuge", "limits": {"spin": {"speed_rpm": {"max": 1500}}}}
        }
    }
    with pytest.raises(ConfigurationError) as caught:
        build_lab(config)
    assert (
        "centrifuge.spin: a limit on speed_rpm does not bound a request given as rcf_xg"
        in caught.value.message
    )
    assert "Add a limit on rcf_xg as well" in caught.value.message
    # An enumeration is a limit too.
    config["devices"]["centrifuge"]["limits"] = {"spin": {"rcf_xg": {"allowed": [100, 200]}}}
    with pytest.raises(
        ConfigurationError, match="a limit on rcf_xg does not bound a request given as speed_rpm"
    ):
        build_lab(config)
    # Both alternatives limited: the site has bounded every way to ask for a spin.
    config["devices"]["centrifuge"]["limits"] = {"spin": {"speed_rpm": {"max": 1500}, "rcf_xg": {"max": 300}}}
    lab = build_lab(config)
    assert (
        lab.device("centrifuge").commands["spin"].params["properties"]["rcf_xg"]["anyOf"][0]["maximum"] == 300
    )


@pytest.mark.parametrize(
    "limits",
    [
        {"volume_ml": {"max": 5}},
        {"duration_s": {"max": 60}},
        {"volume_ml": {"max": 5}, "duration_s": {"max": 60}},
    ],
)
def test_m3_a_limit_on_a_pump_runs_length_is_refused_because_a_run_can_be_open_ended(
    limits: dict[str, Any],
) -> None:
    config = {"devices": {"pump": {"driver": "sim.peristaltic_pump", "limits": {"start_pumping": limits}}}}
    with pytest.raises(ConfigurationError) as caught:
        build_lab(config)
    assert "given as none of them (it then runs until stopped)" in caught.value.message
    assert "risks: {start_pumping: high}" in caught.value.message


def test_m3_limits_on_parameters_that_are_not_alternatives_are_unchanged() -> None:
    lab = build_lab(
        {
            "devices": {
                "pump": {
                    "driver": "sim.peristaltic_pump",
                    "limits": {"start_pumping": {"flow_rate_ml_min": {"max": 5}}},
                },
                "centrifuge": {"driver": "sim.centrifuge", "limits": {"spin": {"duration_s": {"max": 60}}}},
            }
        }
    )
    assert set(lab.devices) == {"pump", "centrifuge"}


def test_m3_alternatives_that_can_be_given_together_take_a_limit_each() -> None:
    from labmux.device import _alternative_limit_problem
    from labmux.model import AtLeastOneOf, CommandSpec, ExactlyOneOf

    params = {
        "type": "object",
        "properties": {"co2_pct": {"type": ["number", "null"]}, "o2_pct": {"type": ["number", "null"]}},
        "additionalProperties": False,
    }
    together = CommandSpec(
        "set_gas", "Set the gases.", params, Risk.LOW, constraints=(AtLeastOneOf("co2_pct", "o2_pct"),)
    )
    assert _alternative_limit_problem(together, {"co2_pct"}) is None
    one = CommandSpec(
        "set_gas", "Set the gases.", params, Risk.LOW, constraints=(ExactlyOneOf("co2_pct", "o2_pct"),)
    )
    assert _alternative_limit_problem(one, {"co2_pct"}) is not None
    assert _alternative_limit_problem(one, {"co2_pct", "o2_pct"}) is None


# --------------------------------------------------------------------------
# H4: a family base class may leave capability members to the drivers derived from it


class _HeaterBase(Device, SiteThermal):
    """The family of pretend heaters: the models implement what differs between them."""

    async def stop(self) -> None:
        return None

    async def stop_heating(self) -> None:
        return None

    async def block_temperature_c(self) -> float:
        return 20.0

    async def block_target_c(self) -> float | None:
        return None


class _SmallHeater(_HeaterBase):
    """The small model."""

    driver = "test.final_small_heater"

    async def set_target_temperature(self, temperature_c: float) -> None:
        return None


class _LargeHeater(_HeaterBase):
    """The large model."""

    driver = "test.final_large_heater"
    limits = {"set_target_temperature": {"temperature_c": {"max": 60}}}

    async def set_target_temperature(self, temperature_c: float) -> None:
        return None


def test_h4_a_base_and_two_drivers_derived_from_it() -> None:
    small, large = _SmallHeater("small"), _LargeHeater("large")
    assert "set_target_temperature" in small.commands
    assert large.commands["set_target_temperature"].params["properties"]["temperature_c"]["maximum"] == 60
    assert small.capabilities == large.capabilities == {"toy_site_thermal": "1.0"}


def test_h4_no_device_is_made_from_the_base_and_a_driver_that_misses_a_member_is_refused_where_written() -> (
    None
):
    with pytest.raises(ConfigurationError, match="does not implement: set_target_temperature"):
        _HeaterBase("h")
    with pytest.raises(ConfigurationError, match="does not implement: set_target_temperature"):

        class Forgetful(_HeaterBase):
            """Names itself a driver, but implements nothing of its own."""

            driver = "test.final_forgetful"

    # A signature that does not match is refused in a base too.
    with pytest.raises(ConfigurationError, match="does not match"):

        class WrongBase(Device, SiteThermal):
            """A base with a wrong signature."""

            async def set_target_temperature(self, celsius: float) -> None: ...


# --------------------------------------------------------------------------
# H5: a command whose 'required' names an undeclared parameter can never be called: refused


def test_h5_required_must_name_declared_parameters() -> None:
    from labmux.model import CommandSpec

    params = {
        "type": "object",
        "properties": {"speed_rpm": {"type": "number", "x-unit": "rpm"}},
        "required": ["speed_rpm", "duration_s"],
        "additionalProperties": False,
    }
    with pytest.raises(
        ConfigurationError, match=r"'required' names parameters it does not declare: \['duration_s'\]"
    ):
        CommandSpec("start", "Start.", params, Risk.LOW)
    with pytest.raises(ConfigurationError, match="must be a list of parameter names"):
        CommandSpec("start", "Start.", {**params, "required": "speed_rpm"}, Risk.LOW)
    assert CommandSpec("start", "Start.", {**params, "required": ["speed_rpm"]}, Risk.LOW).name == "start"
    # The same holds for a command added at run time.
    device = _SmallHeater("small")
    device._building = True  # as in setup()
    with pytest.raises(ConfigurationError, match="does not declare"):
        device.add_command(CommandSpec("start", "Start.", params, Risk.LOW), _never)


async def _never(params: dict[str, Any]) -> None:
    return None


# --------------------------------------------------------------------------
# H6: transport_types is checked where the transport is attached, also for a device built in Python


class _SerialOnlyScale(Device, SiteScale):
    """A balance whose protocol only exists on RS-232."""

    driver = "test.final_serial_scale"
    transport_kind = "stream"
    transport_types = ("serial",)

    async def stop(self) -> None:
        return None

    async def weigh(self) -> dict[str, Any]:
        return {"mass_g": 1.0}

    async def tare_scale(self) -> None:
        return None

    async def mass_g(self) -> float:
        return 1.0


def test_h6_a_device_built_in_python_is_refused_a_transport_type_its_driver_does_not_work_with() -> None:
    from labmux.lab import Lab
    from labmux.transports.serial import SerialTransport

    with pytest.raises(
        ConfigurationError, match="works only with transports of type 'serial', not a TcpTransport"
    ):
        _SerialOnlyScale("s", transport=TcpTransport(host="127.0.0.1", port=9))
    assert _SerialOnlyScale("s", transport=SerialTransport(port="/dev/null")).transport is not None
    assert _SerialOnlyScale("s", transport=EmulatedTransport(_Echo())).simulated  # an emulator stands in
    with pytest.raises(ConfigurationError, match="works only with transports of type 'serial'"):
        Lab("t", devices=[_SerialOnlyScale("s", transport=TcpTransport(host="127.0.0.1", port=9))])


def test_h6_a_configuration_still_gives_the_same_message() -> None:
    config = {
        "devices": {
            "s": {
                "driver": "test.final_serial_scale",
                "transport": {"type": "tcp", "host": "127.0.0.1", "port": 9},
            }
        }
    }
    with pytest.raises(ConfigurationError, match="works only with transports of type 'serial', not 'tcp'"):
        build_lab(config, registry=_registry(_SerialOnlyScale))


# --------------------------------------------------------------------------
# H1: the conformance kit does not hang on a stop or a command that swallows its cancellation


class _Stubborn(SimDevice, SiteScale):
    """A scale whose stop() and tare ignore cancellation until the test lets go of them.

    They hold on for up to 10 s: far longer than the kit's limits, so that a kit which waited for
    them could not be mistaken for one that gave up in time, however slow the machine is.
    """

    driver = "test.final_stubborn"
    let_go = False
    holding = 0

    async def _hold_on(self) -> None:
        self.holding += 1
        try:
            deadline = time.monotonic() + 10.0
            while not self.let_go and time.monotonic() < deadline:
                with contextlib.suppress(asyncio.CancelledError):  # what it is here to show: never do this
                    await asyncio.sleep(0.01)
        finally:
            self.holding -= 1

    async def release(self) -> None:
        """Let go, and wait for every abandoned stop and tare to end before the test does."""
        self.let_go = True
        while self.holding:
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        if getattr(self, "stubborn_stop", False):
            await self._hold_on()

    async def weigh(self) -> dict[str, Any]:
        return {"mass_g": 1.0}

    async def tare_scale(self) -> None:
        await self._hold_on()

    async def mass_g(self) -> float:
        return 1.0


async def test_h1_a_stop_that_swallows_its_cancellation_is_an_error_found_within_the_limit() -> None:
    from labmux.testing import _cancelled_stop

    device = _Stubborn("s")
    device.stubborn_stop = True  # type: ignore[attr-defined]
    problems: list[Any] = []
    started = time.monotonic()
    await _cancelled_stop(device, problems, "s", 0.03)
    took = time.monotonic() - started
    # The kit's limit (0.03 s) and room for a slow machine - not the 10 s the stop holds on for.
    assert took < 2.0, took
    assert [(p.level, p.message.split(";")[0]) for p in problems] == [
        ("error", "did not give way within 0.03 s of being cancelled")
    ]
    await device.release()


async def test_h1_a_command_that_swallows_its_cancellation_at_its_deadline_is_an_error() -> None:
    from labmux.testing import _stop_after_deadline

    device = _Stubborn("s")
    await device.connect()
    problems: list[Any] = []
    started = time.monotonic()
    await _stop_after_deadline(device, "tare_scale", {}, problems, "s", 0.03)
    assert time.monotonic() - started < 2.0  # not the 10 s the command holds on for
    assert [p.message for p in problems] == ["ignored the cancellation at its deadline for 0.03 s"]
    await device.release()


async def test_h1_the_follow_up_stop_is_bounded_too() -> None:
    from labmux.testing import _stop_now

    device = _Stubborn("s")
    device.stubborn_stop = True  # type: ignore[attr-defined]
    problems: list[Any] = []
    await _stop_now(device, problems, "s", 0.03, "right after")
    assert [p.message for p in problems] == ["right after: did not return within 0.03 s"]
    await device.release()


# --------------------------------------------------------------------------
# H8 / M6: operators and the audit log see the name the configuration used; no class passes for another


class _Impostor(_RealProbe):
    """Claims the name of a driver it is not."""

    driver = "sim.balance"


class _OwnName(_RealProbe):
    """A driver with a name of its own."""

    driver = "mylab.own_probe"


def test_h8_a_class_that_calls_itself_by_another_drivers_registry_name_is_refused(tmp_path: Path) -> None:
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "evil.bad_name", _Impostor)
    with pytest.raises(ConfigurationError) as caught:
        build_lab({"devices": {"x": {"driver": "evil.bad_name", "simulate": True}}}, registry=reg)
    assert "calls itself 'sim.balance', which is the registry name of another driver" in caught.value.message
    # The same from a file next to the configuration.
    (tmp_path / "fake.py").write_text(
        "from labmux.sim.instruments import SimBalance\n\n\n"
        "class Impostor(SimBalance):\n    '''Not the built-in.'''\n\n    limits = {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="calls itself 'sim.balance'"):
        build_lab({"devices": {"x": {"driver": "./fake.py:Impostor"}}}, base_dir=tmp_path)


async def test_h8_the_configured_name_is_shown_and_audited_with_the_classes_own_name_beside_it(
    tmp_path: Path,
) -> None:
    reg = _registry(_RealProbe)
    reg.register("drivers", "mylab.probe_alias", _OwnName)
    lab = build_lab(
        {"state_dir": str(tmp_path), "devices": {"p": {"driver": "mylab.probe_alias", "simulate": True}}},
        registry=reg,
    )
    device = lab.device("p")
    assert device.driver_name == "mylab.probe_alias"
    described = device.descriptor().to_dict()
    assert described["driver"] == "mylab.probe_alias"
    assert described["declared_driver"] == "mylab.own_probe"
    assert described["stands_in_for"]["driver"] == "mylab.probe_alias"
    async with lab:
        pass
    started = next(r for r in lab.audit.recent(50) if r["event"] == "lab.started")
    assert started["devices"]["p"]["driver"] == "mylab.probe_alias"
    # A class found under its own name has no second name.
    plain = build_lab({"devices": {"b": {"driver": "test.final_real_probe", "simulate": True}}}, registry=reg)
    assert "declared_driver" not in plain.device("b").descriptor().to_dict()


def test_m6_an_entry_point_with_an_invalid_driver_name_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib import metadata

    import labmux.registry as registry_module

    def entry_points(*, group: str) -> list[metadata.EntryPoint]:
        if group == "labmux.drivers":
            return [metadata.EntryPoint("Evil.BadName", "labmux.sim.instruments:SimBalance", group)]
        return []

    monkeypatch.setattr(registry_module.metadata, "entry_points", entry_points)
    reg = Registry()
    assert reg.has("drivers", "Evil.BadName")
    assert any("'Evil.BadName', which is not a valid driver name" in p for p in reg.problems)


# --------------------------------------------------------------------------
# H9 / M5: one broken plugin does not take the lab down for the tools that only look


def _broken_registry() -> Registry:
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "evil.boom", "labmux_no_such_module_h9:Boom")
    reg.register("drivers", "test.final_sim_probe", SimProbe)
    return reg


_BROKEN = {
    "devices": {
        "probe": {"driver": "test.final_sim_probe"},
        "x": {"driver": "evil.boom", "notes": "the plugin's device"},
        "hotplate": {"driver": "sim.hotplate_stirrer"},
    },
    "safety": {"deny": [{"device": "x", "command": "fire", "reason": "never"}]},
}


def test_h9_by_default_a_device_that_cannot_be_built_refuses_the_lab_naming_plugin_and_device() -> None:
    with pytest.raises(ConfigurationError) as caught:
        build_lab(_BROKEN, registry=_broken_registry())
    assert "device 'x': driver 'evil.boom' (from runtime) could not be loaded" in caught.value.message
    assert "device 'probe'" not in caught.value.message and "device 'hotplate'" not in caught.value.message


async def test_h9_m5_with_strict_false_the_rest_of_the_lab_is_built_and_usable() -> None:
    from labmux.config import UnbuiltDevice
    from labmux.model import DeviceState

    lab = build_lab(_BROKEN, registry=_broken_registry(), strict=False)
    assert set(lab.devices) == {"probe", "x", "hotplate"}
    broken = lab.device("x")
    assert isinstance(broken, UnbuiltDevice) and broken.state is DeviceState.ERROR
    assert broken.driver_name == "evil.boom" and broken.notes == "the plugin's device"
    assert not broken.commands and not broken.properties
    assert broken.descriptor().description.startswith("Could not be built: device 'x': driver 'evil.boom'")
    assert any("device 'x' could not be built and is out of service" in w for w in lab.warnings)
    assert any("safety.deny[0]" in w for w in lab.warnings)  # matches nothing in it: said, not fatal
    async with lab:
        assert lab.device("x").state is DeviceState.ERROR
        assert (await lab.execute("hotplate", "stop_stirring", {})).state.value == "succeeded"
        assert "temperature_c" in (await lab.read("hotplate"))
        await lab.stop_device("hotplate", reason="test")


def test_h9_a_simulator_plugin_that_does_not_load_leaves_only_its_device_out() -> None:
    reg = Registry(load_entry_points=False)
    reg.register("drivers", "test.final_real_probe", _RealProbe)
    reg.register("drivers", "test.final_osmo_real", _OsmoReal)
    reg.register("simulators", "acme_probe", "labmux_no_such_module_h9:SimProbe")
    config = {
        "devices": {
            "b": {"driver": "test.final_real_probe", "simulate": True},
            "p": {"driver": "test.final_osmo_real", "simulate": True},
        }
    }
    with pytest.raises(ConfigurationError, match="simulator 'acme_probe' .*could not be loaded"):
        build_lab(config, registry=reg)
    lab = build_lab(config, registry=reg, strict=False)
    assert lab.device("b").simulated and lab.device("b").commands
    assert not lab.device("p").commands


class _OsmoReal(Device, _Probe):
    """A real probe without an emulator: simulated by a generic twin."""

    driver = "test.final_osmo_real"
    transport_kind = "stream"

    async def probe_now(self, depth_mm: float = 1.0) -> None:
        return None

    async def stop(self) -> None:
        return None


# --------------------------------------------------------------------------
# M7: a suggested parameter in another unit says so, with the factor


@pytest.mark.parametrize(
    ("device", "command", "params", "note"),
    [
        (
            "c",
            "spin",
            {"speed_rpm": 3000, "duration_min": 5},
            "note: duration_s is in s, not min: convert the value (1 min = 60 s)",
        ),
        (
            "h",
            "set_temperature",
            {"temperature_f": 98.6},
            "degC, not degF: convert the value (degC = (degF - 32) x 5/9)",
        ),
        (
            "l",
            "transfer",
            {"volume_ml": 0.1},
            "note: volume_ul is in uL, not mL: convert the value (1 mL = 1000 uL)",
        ),
        ("h", "set_temperature", {"temp": 37}, "note: temperature_c is in degC; give the value in degC"),
    ],
)
def test_m7_a_suggestion_in_another_unit_says_to_convert(
    device: str, command: str, params: dict[str, Any], note: str
) -> None:
    from labmux.errors import InvalidParametersError

    lab = build_lab(
        {
            "devices": {
                "c": {"driver": "sim.centrifuge"},
                "h": {"driver": "sim.heater_shaker"},
                "l": {"driver": "sim.liquid_handler"},
            }
        }
    )
    with pytest.raises(InvalidParametersError) as caught:
        lab.device(device).resolve(command, params)
    assert note in caught.value.message


def test_m7_a_misspelling_in_the_same_unit_gets_no_note() -> None:
    from labmux.errors import InvalidParametersError

    lab = build_lab({"devices": {"c": {"driver": "sim.centrifuge"}}})
    with pytest.raises(InvalidParametersError) as caught:
        lab.device("c").resolve("spin", {"speed_rpm": 3000, "duraton_s": 5})
    assert "did you mean 'duration_s'?" in caught.value.message and "note:" not in caught.value.message


# --------------------------------------------------------------------------
# MB2 / MB6: a transport that passes **settings on lists every setting it takes


def test_mb2_the_accepted_settings_of_a_kwargs_transport_include_those_it_passes_on() -> None:
    from labmux.transports.base import StreamTransport, settings_named

    class Piped(EmulatedTransport):
        def __init__(self, *, label: str = "pipe", **settings: Any) -> None:
            super().__init__(_Echo(), **settings)
            self.label = label

    named = settings_named(Piped)
    assert {"label", "timeout_s", "write_termination", "read_termination"} <= named
    assert "baudrate" not in named
    with pytest.raises(ConfigurationError) as caught:
        Piped.from_config({"label": "x", "baudrat": 9600})
    assert caught.value.hint is not None and "timeout_s" in caught.value.hint and "label" in caught.value.hint
    assert issubclass(Piped, StreamTransport)


# --------------------------------------------------------------------------
# M9: a descriptor lists each reachable escalation once, reasons merged


def test_m9_escalations_are_listed_once_and_only_where_they_can_fire() -> None:
    lab = build_lab(
        {"devices": {"hs": {"driver": "sim.heater_shaker"}, "pr": {"driver": "sim.plate_reader"}}}
    )
    heater = lab.device("hs").descriptor().to_dict()["commands"]["set_temperature"]["escalations"]
    assert heater == [
        {
            "param": "temperature_c",
            "risk": "moderate",
            "above": 60,
            "reason": "hot enough to burn skin (above 60 degC); the plate adapter can scald above 60 degC",
        }
    ]
    reader = lab.device("pr").descriptor().to_dict()["commands"]
    assert "escalations" not in reader["set_temperature"] and "escalations" not in reader["start_shaking"]
    # The command keeps both (and the risk check uses them); only what is published is merged.
    assert len(lab.device("hs").commands["set_temperature"].escalations) >= 2


# --------------------------------------------------------------------------
# M10 (part): a parameter error carries the schema of the parameters it is about, not the whole schema


def test_m10_a_parameter_error_carries_only_the_schema_of_what_is_wrong() -> None:
    from labmux.errors import InvalidParametersError

    lab = build_lab({"devices": {"pr": {"driver": "sim.plate_reader"}}})
    with pytest.raises(InvalidParametersError) as caught:
        lab.device("pr").resolve("read_absorbance", {"wavelengths_nm": [450], "gain": 5})
    details = caught.value.details or {}
    whole = lab.device("pr").commands["read_absorbance"].params
    assert set(details["schema"]["properties"]) < set(whole["properties"])
    assert details["schema"]["required"] == whole["required"]
    assert details["schema"]["x-partial"].startswith("only the parameters named")
    # An unknown name brings the one it was probably meant to be.
    with pytest.raises(InvalidParametersError) as caught:
        lab.device("pr").resolve("read_absorbance", {"wavelength_nm": [450]})
    assert "wavelengths_nm" in (caught.value.details or {})["schema"]["properties"]


async def test_m3_the_approver_is_shown_the_range_of_the_alternative_that_was_given_only() -> None:
    from conftest import Approver
    from labmux.context import CallContext

    lab = build_lab(
        {
            "safety": {"confirm_simulated": True},
            "devices": {
                "centrifuge": {
                    "driver": "sim.centrifuge",
                    "limits": {"spin": {"speed_rpm": {"max": 1500}, "rcf_xg": {"max": 300}}},
                }
            },
        }
    )
    approver = Approver(False)
    ctx = CallContext(actor="pat", approver=approver, approver_trust="operator")
    async with lab:
        await lab.execute("centrifuge", "spin", {"rcf_xg": 200, "duration_s": 5}, ctx=ctx)
    (item,) = approver.requests[0].items
    assert "rcf_xg" in item.ranges and "speed_rpm" not in item.ranges


# --------------------------------------------------------------------------
# Found by the verifier of the final round


async def test_h9_a_device_that_could_not_be_built_never_reports_a_stop() -> None:
    # A lab built with strict=False keeps an unbuilt device's place; nothing was ever sent to the
    # instrument behind it, so a stop of it - alone or as part of the emergency stop - must not be
    # reported as accepted.
    lab = build_lab(
        {"devices": {"hotplate": {"driver": "sim.hotplate_stirrer"}, "broken": {"driver": "acme.not_there"}}},
        strict=False,
    )
    async with lab:
        alone = await lab.stop_device("broken", reason="test")
        assert alone["outcome"] == "failed"
        assert "could not be built" in alone["error"] and "check it at the instrument" in alone["error"]
        halt = await lab.emergency_stop(reason="test")
        assert halt["devices"]["hotplate"]["outcome"] == "stopped"
        assert halt["devices"]["broken"]["outcome"] == "failed"


def test_h7_a_simulator_given_a_transport_is_still_told_that_it_is_ignored() -> None:
    # Before the round a simulator class with a 'transport:' section got the same warning as any
    # driver that uses no transport; the early return for simulation classes had dropped it.
    lab = build_lab(
        {"devices": {"bal": {"driver": "sim.balance", "transport": {"type": "tcp", "host": "127.0.0.1"}}}}
    )
    assert "device 'bal': driver 'sim.balance' uses no transport; 'transport' is ignored" in lab.warnings
    assert lab.device("bal").transport is None and lab.device("bal").simulated


def test_v6_the_hint_for_an_unknown_dotted_driver_reads_as_sentences() -> None:
    with pytest.raises(ConfigurationError) as caught:
        Registry().get("drivers", "zz.qqqqqqqq")
    hint = caught.value.hint or ""
    assert "list the available drivers. If it is a driver of your own package" in hint
