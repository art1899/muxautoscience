"""Declarative drivers: the format, the loader's safety rules, and the two shipped drivers."""

from __future__ import annotations

import asyncio
import json
import re
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

from conftest import Approver
from labmux import CallContext, Lab
from labmux.capability import class_interface
from labmux.declarative import (
    CheckResult,
    DeclarativeDevice,
    driver_json_schema,
    load_driver,
    load_driver_file,
    run_checks,
)
from labmux.device import Device
from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    DriverError,
    IdentityMismatchError,
    InterlockError,
    InvalidParametersError,
)
from labmux.jobs import JobState
from labmux.model import DeviceState, Maturity, Risk
from labmux.testing import static_findings
from labmux.transports.emulated import EmulatedTransport, LineEmulator, ScriptedEmulator

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]
DEFINITIONS = ROOT / "src" / "labmux" / "drivers" / "definitions"
SHIPPED = sorted(DEFINITIONS.glob("*.yaml"))
DOCS = ROOT / "docs" / "declarative-drivers.md"


# ---------------------------------------------------------------- helpers


def define(text: str, source: str = "<test>") -> type[Device]:
    return load_driver(yaml.safe_load(textwrap.dedent(text)), source=source)


def problems(text: str) -> str:
    """The message of the ConfigurationError that loading ``text`` raises."""
    with pytest.raises(ConfigurationError) as info:
        define(text)
    return info.value.message


def device(
    cls: type[Device],
    replies: dict[str, Any] | LineEmulator | None = None,
    *,
    options: dict[str, Any] | None = None,
    sleeps: list[float] | None = None,
) -> tuple[DeclarativeDevice, LineEmulator]:
    emulator = replies if isinstance(replies, LineEmulator) else ScriptedEmulator(replies or {})
    # The emulator answers while it is written to: a short listen after a send: misses nothing.
    transport = EmulatedTransport(emulator, timeout_s=0.2, resync_settle_s=0.02)
    dev = cls("dev", transport=transport, options=options or {})
    assert isinstance(dev, DeclarativeDevice)
    if sleeps is not None:

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            await asyncio.sleep(0)

        vars(dev)["_sleep"] = fake_sleep
    return dev, emulator


def received(emulator: LineEmulator) -> list[str]:
    assert isinstance(emulator, ScriptedEmulator)
    return emulator.received


#: A small but complete file, extended by many tests below.
BATH = """
labmux_driver: 1
driver: acme.thermo_bath
vendor: ACME
model: TB-100
description: Refrigerated circulating bath (RS-232).
transport:
  defaults: {baudrate: 9600, write_termination: "\\n", read_termination: "\\n"}
options:
  address: {type: integer, default: 1, minimum: 0, maximum: 99, description: Bus address.}
identify:
  query: "*IDN?"
  parse: "{vendor},{model},{serial},{firmware}"
  expect: {model: "TB-1*"}
errors:
  replies:
    - match: "ERR{code:d}"
      message: "the bath reported error {code}"
      codes: {1: over-temperature cut-out, 2: liquid level low}
capabilities: [temperature_control]
properties:
  temperature_c: {query: "RT", parse: "{value:f}"}
  target_temperature_c: {query: "RS", parse: "{value:f} {on:d}", null_when: "on == 0"}
commands:
  set_temperature:
    unsupported: [ramp_rate_c_min]
    steps:
      - send: "SS{address:02d} {temperature_c:.2f}"
      - query: "SO 1"
        expect: "OK"
  stop_temperature_control:
    query: "SO 0"
    expect: "OK"
stop:
  - {query: "SO 0", expect: "OK"}
limits:
  set_temperature: {temperature_c: {min: -20, max: 150}}
checks:
  - call: set_temperature
    params: {temperature_c: 37}
    exchange: [["SS01 37.00", null], ["SO 1", "OK"]]
  - read: temperature_c
    exchange: [["RT", "36.98"]]
    value: 36.98
  - call: set_temperature
    params: {temperature_c: 37}
    exchange: [["SS01 37.00", null], ["SO 1", "ERR2"], ["SO 0", "OK"]]
    error: "liquid level low"
"""


@pytest.fixture
def bath() -> type[Device]:
    return define(BATH)


def extension(body: str, extra: str = "") -> type[Device]:
    """A device with no capability and one extension command ``run`` whose definition is ``body``."""
    lines = [
        "labmux_driver: 1",
        "driver: acme.widget",
        "description: A widget.",
        "capabilities: []",
        textwrap.dedent(extra).strip(),
        "extensions:",
        "  commands:",
        "    run:",
        textwrap.indent(textwrap.dedent(body).strip(), " " * 6),
        "stop: [{send: HALT}]",
    ]
    return load_driver(yaml.safe_load("\n".join(lines)), source="<test>")


# ---------------------------------------------------------------- the shipped drivers


def test_both_shipped_drivers_are_present() -> None:
    assert [p.name for p in SHIPPED] == ["namur_hotplate_stirrer.yaml", "scpi_power_supply.yaml"]


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
async def test_shipped_driver_checks_pass(path: Path) -> None:
    cls = load_driver_file(path)
    results = await run_checks(cls)
    assert results
    assert all(r.passed for r in results), "\n".join(str(r) for r in results)


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_driver_is_honest_and_lint_clean(path: Path) -> None:
    cls = load_driver_file(path)
    assert cls.maturity is Maturity.EXPERIMENTAL
    assert "not been run against a real instrument" in " ".join((cls.__doc__ or "").split())
    assert [str(f) for f in static_findings(cls) if f.level == "error"] == []
    assert issubclass(cls, DeclarativeDevice)
    assert cls.definition_warnings == ()
    assert "VERIFY" in path.read_text()


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_checks_cover_every_member_and_an_error(path: Path) -> None:
    cls = load_driver_file(path)
    assert issubclass(cls, DeclarativeDevice)
    program = cls._lm()
    called = {c.target for c in program.checks if c.kind == "call"}
    read = {c.target for c in program.checks if c.kind == "read"}
    assert called == set(program.commands)
    assert read == set(program.properties)
    assert any(c.kind == "stop" for c in program.checks)
    assert any(c.kind == "identify" for c in program.checks)
    assert sum(c.error is not None for c in program.checks) >= 2


def test_generic_module_exposes_the_classes() -> None:
    from labmux.drivers.generic import NamurHotplateStirrer, ScpiPowerSupply

    assert ScpiPowerSupply.driver == "scpi.power_supply"
    assert NamurHotplateStirrer.driver == "namur.hotplate_stirrer"
    assert set(class_interface(ScpiPowerSupply).capabilities) == {"power_supply"}
    assert set(class_interface(NamurHotplateStirrer).capabilities) == {
        "temperature_control",
        "temperature_sensing",
        "stirring",
    }
    namur = NamurHotplateStirrer
    assert isinstance(namur, type) and issubclass(namur, DeclarativeDevice)
    assert namur.transport_defaults["bytesize"] == 7
    assert namur.transport_defaults["parity"] == "E"
    assert namur.transport_defaults["write_termination"] == " \r\n"
    assert namur.transport_types == ("serial",)
    assert ScpiPowerSupply.transport_kind == "stream"
    assert ScpiPowerSupply.transport_defaults["port"] == 5025


def test_shipped_files_have_no_reset_on_connect_and_scpi_reads_only_queries() -> None:
    scpi = (DEFINITIONS / "scpi_power_supply.yaml").read_text()
    assert "*RST" not in scpi.split("checks:")[0].replace("# No *RST", "")
    from labmux.drivers.generic import ScpiPowerSupply

    assert issubclass(ScpiPowerSupply, DeclarativeDevice)
    program = ScpiPowerSupply._lm()
    for cmd in program.commands.values():
        for step in cmd.steps:
            if step.kind == "query":
                assert step.template is not None and step.template.header.endswith("?")
            if step.kind == "send":
                assert step.template is not None and not step.template.header.endswith("?")
    assert [s.kind for s in program.stop] == ["send"]


class ScpiSupply(LineEmulator):
    """Just enough of a SCPI power supply for the integration tests."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.volt = self.curr = 0.0
        self.on = False
        self.errors: list[str] = []

    def handle(self, line: str) -> str | None:
        self.lines.append(line)
        header, _, arg = line.partition(" ")
        if header == "*IDN?":
            return "ACME Instruments,PS-3005,SN1234,1.2.3"
        if header == "SYST:ERR?":
            return self.errors.pop(0) if self.errors else '+0,"No error"'
        if header == "VOLT":
            value = float(arg)
            if value > 30:
                self.errors.append('-222,"Data out of range"')
            else:
                self.volt = value
            return None
        if header == "CURR":
            self.curr = float(arg)
            return None
        if header == "OUTP":
            self.on = arg == "ON"
            return None
        if header == "OUTP?":
            return "1" if self.on else "0"
        if header == "MEAS:VOLT?":
            return f"{self.volt if self.on else 0.0:.4E}"
        if header == "MEAS:CURR?":
            return "0.0000"
        if header == "VOLT?":
            return f"{self.volt:.3f}"
        if header == "CURR?":
            return f"{self.curr:.3f}"
        self.errors.append('-113,"Undefined header"')
        return None


async def test_scpi_supply_through_a_lab(ctx: CallContext, approver: Approver) -> None:
    from labmux.drivers.generic import ScpiPowerSupply

    supply = ScpiSupply()
    psu = ScpiPowerSupply("psu", transport=EmulatedTransport(supply, timeout_s=0.2))
    lab = Lab("bench")
    lab.add_device(psu)
    async with lab:
        assert psu.identity == {
            "vendor": "ACME Instruments",
            "model": "PS-3005",
            "serial": "SN1234",
            "firmware": "1.2.3",
        }
        assert supply.lines == ["*IDN?"]  # nothing else on connect: no *RST, no *CLS

        described = lab.describe_device("psu")
        assert described["maturity"] == "experimental"
        assert described["commands"]["set_output"]["params"]["properties"]["voltage_v"]["maximum"] == 60

        with pytest.raises(InterlockError, match="call set_output first"):  # setpoints not given yet
            await lab.execute("psu", "enable_output", ctx=ctx)
        assert "OUTP ON" not in supply.lines

        job = await lab.execute("psu", "set_output", {"voltage_v": 12, "current_limit_a": 0.5}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED, job.error
        job = await lab.execute("psu", "enable_output", ctx=ctx)
        assert job.state is JobState.SUCCEEDED, job.error
        assert bool(supply.on)  # bool(): mypy would otherwise take 'on' as true for the rest of the test
        values = await lab.read("psu", ["output_enabled", "output_voltage_v", "target_voltage_v"])
        assert values["output_enabled"] == {"value": True}
        assert values["output_voltage_v"]["value"] == pytest.approx(12.0)
        assert values["output_voltage_v"]["unit"] == "V"

        failed = await lab.execute("psu", "set_output", {"voltage_v": 40, "current_limit_a": 0.5}, ctx=ctx)
        assert failed.state is JobState.FAILED
        assert failed.error is not None
        assert "-222" in failed.error["message"]

        with pytest.raises(InvalidParametersError):  # the file's limit, enforced before any approval
            await lab.execute("psu", "set_output", {"voltage_v": 70, "current_limit_a": 0.5}, ctx=ctx)

        before = len(supply.lines)
        await lab.emergency_stop("test")
        for _ in range(50):
            if "OUTP OFF" in supply.lines[before:]:
                break
            await asyncio.sleep(0.01)
        assert "OUTP OFF" in supply.lines[before:]
        assert not supply.on
    assert all(r.risk in ("moderate", "low") for r in (i for req in approver.requests for i in req.items))


async def test_direct_calls_take_positional_arguments() -> None:
    from labmux.drivers.generic import ScpiPowerSupply

    supply = ScpiSupply()
    psu = ScpiPowerSupply("psu", transport=EmulatedTransport(supply, timeout_s=0.2))
    await psu.connect()
    await psu.set_output(5, 0.1)  # type: ignore[attr-defined]
    assert supply.lines[-3:] == ["VOLT 5.0000", "CURR 0.1000", "SYST:ERR?"]
    with pytest.raises(InvalidParametersError):
        await psu.set_output(5)  # type: ignore[attr-defined]
    await psu.disconnect()


async def test_namur_cancelled_timed_stir_runs_the_stop_steps() -> None:
    from labmux.drivers.generic import NamurHotplateStirrer

    emulator = ScriptedEmulator(
        {"IN_SP_4": "500.0 4", "IN_NAME": "RCT digital"},
        command_termination=" \r\n",
        reply_termination="\r\n",
    )
    transport = EmulatedTransport(
        emulator, timeout_s=0.2, write_termination=" \r\n", read_termination="\r\n", resync_settle_s=0.02
    )
    dev = NamurHotplateStirrer("stirrer", transport=transport)
    assert isinstance(dev, DeclarativeDevice)
    forever = asyncio.Event()

    async def slow_sleep(seconds: float) -> None:
        if seconds >= 1:
            await forever.wait()

    vars(dev)["_sleep"] = slow_sleep
    await dev.connect()
    task = asyncio.create_task(dev.invoke("start_stirring", {"speed_rpm": 500, "duration_s": 600}))
    for _ in range(100):
        if "IN_SP_4" in emulator.received:
            break
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.01)
    # The wait releases the transport: a reading goes through while it stirs.
    assert "START_4" in emulator.received
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert emulator.received[-2:] == ["STOP_1", "STOP_4"]


async def test_namur_identity_reported_and_a_wrong_instrument_refused() -> None:
    cls = define(
        (DEFINITIONS / "namur_hotplate_stirrer.yaml")
        .read_text()
        .replace('parse: "{model}"', 'parse: "{model}"\n  expect: {model: "RCT*"}')
    )
    dev, _ = device(cls, {"IN_NAME": "C-MAG HS7"})
    with pytest.raises(IdentityMismatchError, match="C-MAG HS7"):
        await dev.connect()
    assert dev.state is DeviceState.ERROR


# ---------------------------------------------------------------- the example file


async def test_bath_full_cycle(bath: type[Device]) -> None:
    dev, emulator = device(
        bath,
        {
            "*IDN?": "ACME,TB-100,42,2.0",
            "SO 1": "OK",
            "SO 0": "OK",
            "RT": " +36.98 ",
            "RS": "37.00 1",
        },
        options={"address": 7},
    )
    await dev.connect()
    assert dev.identity["serial"] == "42"
    await dev.invoke("set_temperature", {"temperature_c": 37})
    assert received(emulator)[-2:] == ["SS07 37.00", "SO 1"]
    assert await dev.read("temperature_c") == pytest.approx(36.98)
    assert await dev.read("target_temperature_c") == 37.0
    await dev.invoke("stop_temperature_control")
    await dev.stop()
    assert received(emulator)[-2:] == ["SO 0", "SO 0"]
    spec = dev.commands["set_temperature"]
    assert "ramp_rate_c_min" not in spec.params["properties"]
    assert spec.params["properties"]["temperature_c"]["maximum"] == 150
    assert spec.capability == "temperature_control"
    with pytest.raises(InvalidParametersError):
        await dev.invoke("set_temperature", {"temperature_c": 37, "ramp_rate_c_min": 1})


async def test_bath_checks_pass_and_report(bath: type[Device]) -> None:
    results = await run_checks(bath)
    assert [r.passed for r in results] == [True, True, True]
    assert str(results[0]).startswith("ok")
    assert results[0].sent == ("SS01 37.00", "SO 1")


async def test_error_reply_names_the_code_and_meaning(bath: type[Device]) -> None:
    dev, _ = device(bath, {"*IDN?": "ACME,TB-100,1,1", "SO 1": "ERR1"})
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_temperature", {"temperature_c": 37})
    assert "error 1: over-temperature cut-out" in info.value.message
    assert info.value.device_code == 1


async def test_unexpected_reply_is_shown_bounded_and_printable(bath: type[Device]) -> None:
    dev, _ = device(bath, {"*IDN?": "ACME,TB-100,1,1", "SO 1": "N\x07O" + "x" * 300, "SO 0": "OK"})
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_temperature", {"temperature_c": 37})
    message = info.value.message
    assert "\x07" not in message and "\\x07" in message
    assert "..." in message and len(message) < 400
    assert "commands.set_temperature.steps[1].expect" in message


async def test_overlong_reply_is_refused(bath: type[Device]) -> None:
    dev, _ = device(bath, {"*IDN?": "ACME,TB-100,1,1", "RT": "1" * 600})
    await dev.connect()
    with pytest.raises(CommunicationError, match="600 characters"):
        await dev.read("temperature_c")


async def test_identity_expectation_from_the_file(bath: type[Device]) -> None:
    dev, _ = device(bath, {"*IDN?": "OTHER,XY-9,1,1"})
    with pytest.raises(IdentityMismatchError, match="model is 'XY-9'"):
        await dev.connect()
    dev, _ = device(bath, {"*IDN?": "garbage"})
    with pytest.raises(IdentityMismatchError, match="does not have the shape"):
        await dev.connect()


async def test_silent_instrument_times_out(bath: type[Device]) -> None:
    dev, _ = device(bath, {"*IDN?": "ACME,TB-100,1,1"})
    await dev.connect()
    with pytest.raises(CommandTimeoutError):
        await dev.read("temperature_c")


def test_bath_generated_class_is_a_real_driver(bath: type[Device]) -> None:
    interface = class_interface(bath)
    assert set(interface.commands) == {"set_temperature", "stop_temperature_control"}
    assert set(interface.properties) == {"temperature_c", "target_temperature_c"}
    assert interface.commands["stop_temperature_control"].spec.stop
    assert bath.unsupported_params == {"set_temperature": ["ramp_rate_c_min"]}
    assert (bath.__doc__ or "").startswith("Refrigerated")
    assert bath.maturity is Maturity.EXPERIMENTAL  # the default when a file says nothing
    assert [f for f in static_findings(bath) if f.level == "error"] == []


def test_generic_twin_sees_the_capability_members(bath: type[Device]) -> None:
    from labmux.sim.twin import build_twin

    _twin, missing = build_twin(bath)
    # Whatever simulators are registered, the twin knows what the driver offers.
    assert all("device-specific" not in m for m in missing)


# ---------------------------------------------------------------- templates and expressions


async def test_template_expressions_formats_and_maps() -> None:
    cls = extension(
        """
        description: Pump at a rate.
        risk: low
        params:
          flow_rate_ml_min: {type: number, minimum: 0, maximum: 100, description: Flow.}
          direction: {type: string, enum: [forward, reverse], description: Direction.}
          prime: {type: boolean, default: false, description: Prime first.}
          note: {type: string, pattern: "[A-Z]{1,4}", optional: true, description: Tag.}
        steps:
          - send: "RAT {flow_rate_ml_min * 1000 / 60:.1f} {round(flow_rate_ml_min)} {max(1, abs(-2))}"
          - send: "DIR {direction} {prime}"
            map: {direction: {forward: INF, reverse: WDR}, prime: {true: "1", false: "0"}}
          - send: "TAG {note}"
            when: note
          - send: "X {int(prime)} {flow_rate_ml_min ** 2:+.1e} {7 // 2} {7 % 4}"
        """
    )
    dev, emulator = device(cls)
    await dev.connect()
    await dev.invoke("run", {"flow_rate_ml_min": 6, "direction": "reverse"})
    assert received(emulator) == ["RAT 100.0 6 2", "DIR WDR 0", "X 0 +3.6e+01 3 3"]
    await dev.invoke("run", {"flow_rate_ml_min": 1.5, "direction": "forward", "prime": True, "note": "AB"})
    assert received(emulator)[-4:-1] == ["RAT 25.0 2 2", "DIR INF 1", "TAG AB"]


@pytest.mark.parametrize("hostile", ["5\nOUTP ON", "1;*RST", "A\rB", "\x00", "é"])
async def test_hostile_text_never_reaches_the_wire(hostile: str) -> None:
    cls = extension(
        """
        description: Label the run.
        risk: low
        params:
          label: {type: string, pattern: "[^,]{1,20}", description: A label.}
        send: "LBL {label}"
        """
    )
    dev, emulator = device(cls)
    await dev.connect()
    with pytest.raises(InvalidParametersError):
        await dev.invoke("run", {"label": hostile})
    assert received(emulator) == []


@pytest.mark.parametrize("hostile", ["5\nOUTP ON", "1;*RST", "forward\n"])
async def test_enum_parameters_reject_anything_else(hostile: str) -> None:
    cls = extension(
        """
        description: Choose a direction.
        risk: low
        params:
          direction: {type: string, enum: [forward, reverse], description: Direction.}
        send: "DIR {direction}"
        """
    )
    dev, emulator = device(cls)
    await dev.connect()
    with pytest.raises(InvalidParametersError):
        await dev.invoke("run", {"direction": hostile})
    assert received(emulator) == []


async def test_numbers_must_be_whole_for_integer_formats() -> None:
    cls = extension(
        """
        description: Go to a position.
        risk: low
        params:
          position_count: {type: number, minimum: 0, maximum: 10, description: Slot.}
        send: "POS {position_count:02d}"
        """
    )
    dev, emulator = device(cls)
    await dev.connect()
    await dev.invoke("run", {"position_count": 3.0})
    assert received(emulator) == ["POS 03"]
    with pytest.raises(InvalidParametersError, match="whole number"):
        await dev.invoke("run", {"position_count": 3.5})


async def test_runtime_expression_limits() -> None:
    cls = extension(
        """
        description: Exercise arithmetic.
        risk: low
        params:
          x_count: {type: number, minimum: -1000000, maximum: 1000000, description: X.}
        send: "V {10 ** x_count} {1 / x_count}"
        """
    )
    dev, emulator = device(cls)
    await dev.connect()
    with pytest.raises(DriverError, match="exponents up to 64"):
        await dev.invoke("run", {"x_count": 999})
    with pytest.raises(DriverError, match="division by zero"):
        await dev.invoke("run", {"x_count": 0})
    await dev.invoke("run", {"x_count": 2})
    assert received(emulator) == ["V 100 0.5"]


async def test_optional_parameter_used_without_when_is_a_driver_error() -> None:
    cls = extension(
        """
        description: Do it.
        risk: low
        params:
          speed_rpm: {type: number, minimum: 0, maximum: 10, optional: true, description: Speed.}
        send: "S {speed_rpm:.0f}"
        """
    )
    dev, emulator = device(cls)
    await dev.connect()
    with pytest.raises(DriverError, match="guard the step"):
        await dev.invoke("run", {})
    assert received(emulator) == []


async def test_wait_until_progress_and_results() -> None:
    states = iter(["BUSY 10", "BUSY 50", "IDLE 100"])
    cls = extension(
        """
        description: Home the axis and report where it ended.
        risk: low
        long_running: true
        result:
          position_mm: {value: "pos / 10", type: number, description: End position.}
          homed: {value: "state == 'IDLE'", type: boolean, description: Whether homing finished.}
        steps:
          - send: "HOME"
          - wait_s: 2.5
          - until: {query: "STAT?", parse: "{state:w} {pos:d}", done: "state == 'IDLE'", poll_s: 0.5, timeout_s: 10}
        """
    )
    sleeps: list[float] = []
    dev, emulator = device(cls, {"STAT?": lambda _line: next(states)}, sleeps=sleeps)
    await dev.connect()
    result = await dev.invoke("run", {})
    assert result == {"position_mm": 10.0, "homed": True}
    assert received(emulator) == ["HOME", "STAT?", "STAT?", "STAT?"]
    assert sleeps == [1.0, 1.0, 0.5, 0.5, 0.5]
    assert dev.commands["run"].long_running


async def test_until_gives_up_after_its_timeout() -> None:
    cls = extension(
        """
        description: Wait for ready.
        risk: low
        long_running: true
        until: {query: "STAT?", expect: "{:w}", done: "false", poll_s: 1, timeout_s: 3}
        """
    )
    sleeps: list[float] = []
    dev, emulator = device(cls, {"STAT?": "BUSY"}, sleeps=sleeps)
    await dev.connect()
    with pytest.raises(CommandTimeoutError, match="still not true after 3 s"):
        await dev.invoke("run", {})
    # Four polls, then the stop steps: a command that gave up is not left running.
    assert received(emulator) == ["STAT?", "STAT?", "STAT?", "STAT?", "HALT"]
    assert sleeps == [1, 1, 1]


async def test_state_require_and_null_when() -> None:
    cls = extension(
        """
        description: Fire.
        risk: high
        operator_checks: [Nobody is in the beam path]
        require:
          - {when: armed, message: arm the device first}
        steps:
          - send: "FIRE"
          - set: {armed: false}
        """,
        extra="""
        state:
          armed: false
        """,
    )
    dev, emulator = device(cls)
    await dev.connect()
    with pytest.raises(InterlockError, match="arm the device first"):
        await dev.precheck("run", {})
    dev._lm_state["armed"] = True
    await dev.precheck("run", {})
    await dev.invoke("run", {})
    assert dev._lm_state["armed"] is False
    await dev.disconnect()
    dev._lm_state["armed"] = True
    await dev.connect()  # a new connection forgets what labmux did before
    assert dev._lm_state["armed"] is False
    assert received(emulator) == ["FIRE"]


# ---------------------------------------------------------------- patterns and properties


@pytest.mark.parametrize(
    ("pattern", "reply", "value"),
    [
        ("{value:f}", "  +1.25E+01  ", 12.5),
        ("{value:f}", "-.5", -0.5),
        ("T={value:f} C", "T= 21.5 C", 21.5),
        ("{value:d},{:w}", "+42,units", 42),
        ("{value:w} {}", "ON something else", "ON"),
        ("{:d} {value}", "3   left  over", "left over"),
        ("/^S\\s+(?P<flag>[SD])\\s+(?P<value>[-0-9.]+) g$/", "S S     12.30 g", "12.30"),
        ("{{{value:d}}}", "{7}", 7),
    ],
)
async def test_reply_patterns(pattern: str, reply: str, value: Any) -> None:
    kind = "string" if isinstance(value, str) else "number"
    name = "reading" if kind == "string" else "reading_count"
    cls = define(
        f"""
        labmux_driver: 1
        driver: acme.meter
        description: A meter.
        transport: {{queries_end_with: "?"}}
        capabilities: []
        extensions:
          properties:
            {name}: {{description: Reading., type: {kind}, query: "R?", parse: {json.dumps(pattern)}}}
        """
    )
    dev, _ = device(cls, {"R?": reply})
    await dev.connect()
    got = await dev.read(name)
    assert got == (pytest.approx(float(value)) if kind == "number" else value)


async def test_property_scale_offset_map_and_verify() -> None:
    cls = define(
        """
        labmux_driver: 1
        driver: acme.meter
        description: A meter.
        transport: {queries_end_with: "?"}
        capabilities: []
        extensions:
          properties:
            temperature_k: {description: Temperature., type: number, query: "T?", parse: "{value:f} {unit:w}", scale: 0.1, offset: 273.15, verify: "unit == 'dC'"}
            lamp_on: {description: Lamp., type: boolean, query: "L?", map: {"0": false, "1": true}}
            mode: {description: Mode., type: string, enum: [idle, run], query: "M?", map: {I: idle, R: run}}
        """
    )
    dev, emulator = device(cls, {"T?": "215 dC", "L?": "1", "M?": "R"})
    await dev.connect()
    assert await dev.read("temperature_k") == pytest.approx(294.65)
    assert await dev.read("lamp_on") is True
    assert await dev.read("mode") == "run"
    assert dev.properties["temperature_k"].unit == "K"
    assert isinstance(emulator, ScriptedEmulator)
    emulator.replies.update({"T?": "215 dF", "L?": "2"})
    with pytest.raises(DeviceError, match="fails the check unit == 'dC'"):
        await dev.read("temperature_k")
    with pytest.raises(DeviceError, match="knows only"):
        await dev.read("lamp_on")


# ---------------------------------------------------------------- error queue and stop


QUEUED = """
labmux_driver: 1
driver: acme.supply
description: A supply.
capabilities: []
errors:
  after_command:
    query: "ERR?"
    parse: '{code:d},"{text}"'
    empty_when: code == 0
    max_reads: 3
    message: "error {code}: {text}"
    codes: {-222: out of range}
extensions:
  commands:
    go:
      description: Go.
      risk: low
      send: "GO"
stop:
  - {send: "OFF"}
  - {query: "CHK?", expect: "OK"}
  - {send: "OFF2"}
"""


async def test_error_queue_is_drained_after_acting_commands() -> None:
    queue = ['-222,"Data out of range"', '-100,"Command error"', '0,"No error"']
    cls = define(QUEUED)
    dev, emulator = device(
        cls, {"ERR?": lambda _line: queue.pop(0) if queue else '0,"No error"', "CHK?": "OK"}
    )
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("go", {})
    assert "error -222: Data out of range: out of range" in info.value.message
    assert "1 more error" in info.value.message
    # The failed command is followed by the stop steps and one more look at the error queue.
    assert received(emulator) == ["GO", "ERR?", "ERR?", "ERR?", "OFF", "CHK?", "OFF2", "ERR?"]
    await dev.invoke("go", {})  # the queue is empty again


async def test_error_queue_that_never_empties_is_bounded() -> None:
    cls = define(QUEUED)
    dev, emulator = device(cls, {"ERR?": '-1,"stuck"', "CHK?": "OK"})
    await dev.connect()
    with pytest.raises(DeviceError, match="still not empty after 3 reads"):
        await dev.invoke("go", {})
    # Three reads after the command, three after the stop steps that follow its failure: never more.
    assert received(emulator) == ["GO", *["ERR?"] * 3, "OFF", "CHK?", "OFF2", *["ERR?"] * 3]


async def test_stop_sends_every_step_even_when_one_fails() -> None:
    cls = define(QUEUED)
    dev, emulator = device(cls, {"CHK?": "FAULT", "ERR?": '0,"No error"'})
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.stop()
    assert received(emulator) == ["OFF", "CHK?", "OFF2", "ERR?"]
    assert info.value.details["note"] == "every stop step was still sent"


# ---------------------------------------------------------------- run_checks reports failures


async def test_run_checks_reports_each_kind_of_failure() -> None:
    text = BATH.split("checks:")[0] + textwrap.dedent(
        """
        checks:
          - call: set_temperature            # wrong message
            params: {temperature_c: 37}
            exchange: [["SS01 38.00", null], ["SO 1", "OK"]]
          - call: set_temperature            # a message the driver never sends
            params: {temperature_c: 37}
            exchange: [["SS01 37.00", null], ["SO 1", "OK"], ["SO 2", "OK"]]
          - read: temperature_c              # wrong value
            exchange: [["RT", "1.0"]]
            value: 2.0
          - call: set_temperature            # expected an error that does not happen
            params: {temperature_c: 37}
            exchange: [["SS01 37.00", null], ["SO 1", "OK"]]
            error: boom
          - read: temperature_c              # the instrument stays silent
            exchange: [["RT", null]]
            value: 1.0
          - call: set_temperature            # invalid parameters fail the check
            params: {temperature_c: 999}
            exchange: []
            error: invalid parameters
        """
    )
    results = await run_checks(define(text))
    assert [r.passed for r in results] == [False, False, False, False, False, True]
    assert "the driver sent 'SS01 37.00', the check expects 'SS01 38.00'" in results[0].problems[0]
    assert "never sent 'SO 2'" in results[1].problems[0]
    assert "expected the value 2.0" in results[2].problems[0]
    assert "but it succeeded" in results[3].problems[0]
    assert "timeout" in results[4].problems[0]
    assert all(isinstance(r, CheckResult) for r in results)
    assert str(results[0]).startswith("FAIL  checks[0]")


async def test_run_checks_refuses_other_classes() -> None:
    with pytest.raises(ConfigurationError):
        await run_checks(Device)


# ---------------------------------------------------------------- validation: every problem, with its place


def test_unknown_keys_get_a_suggestion_and_all_problems_are_listed() -> None:
    text = (
        BATH.replace("vendor: ACME", "vendro: ACME")
        .replace('    expect: "OK"\nstop:', '    expct: "OK"\nstop:')
        .replace('query: "RT"', 'qeury: "RT"')
    )
    message = problems(text)
    assert "vendro: unknown key; did you mean 'vendor'?" in message
    assert "commands.stop_temperature_control.expct: unknown key; did you mean 'expect'?" in message
    assert "properties.temperature_c.qeury: unknown key; did you mean 'query'?" in message
    assert "properties.temperature_c: 'query' is missing" in message  # everything is reported at once


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (("labmux_driver: 1", "labmux_driver: 2"), "labmux_driver: this labmux reads format version 1"),
        (("driver: acme.thermo_bath", "driver: Thermo Bath"), "driver: 'Thermo Bath' is not a driver name"),
        (("model: TB-100", "model: TB-100\nmaturity: simulated"), "is not one of experimental, community"),
        (("capabilities: [temperature_control]", "capabilities: [temperature_controll]"), "did you mean"),
        (
            ('  stop_temperature_control:\n    query: "SO 0"\n    expect: "OK"\n', ""),
            "requires 'stop_temperature_control', which the file does not map",
        ),
        (
            ("commands:\n", "commands:\n  set_pump_speed: {send: PM}\n"),
            "commands.set_pump_speed: no listed capability defines this command; device-specific commands go "
            "under extensions.commands",
        ),
        (("commands:\n", "commands:\n  temperature_c: {send: X}\n"), "is a property of the capability"),
        (("SS{address:02d}", "SS{adress:02d}"), "unknown name 'adress'; did you mean 'address'?"),
        (("{temperature_c:.2f}", "{temperature_c:.2f}\\n"), "control or non-ASCII character"),
        (('stop:\n  - {query: "SO 0", expect: "OK"}\n', ""), "but no stop: steps"),
        (("{value:f} {on:d}", "{value:f}{on:d}"), "two fields directly next to each other"),
        (('{value:f}"}', '{value:q}"}'), "unknown field type 'q'"),
        (('expect: "OK"\n  stop', 'expect: "/(a+)+/"\n  stop'), "can take forever"),
        (("{min: -20, max: 150}", "{min: -20, max: 4000}"), "a driver file can only narrow a range"),
        (("limits:", "risks: {set_temperature: safe}\nlimits:"), "cannot lower the risk of set_temperature"),
        (("limits:", "risks: {stop_temperature_control: high}\nlimits:"), "is a stop command"),
        (
            ("limits:", "escalations: {set_temperature: [{param: temp, above: 5, risk: high}]}\nlimits:"),
            "has no parameter 'temp'",
        ),
        (("unsupported: [ramp_rate_c_min]", "unsupported: [temperature_c]"), "required by the capability"),
        (('null_when: "on == 0"', 'null_when: "on == 0", scale: x'), "unknown name 'x'"),
        (('null_when: "on == 0"', 'null_when: "on == 0", scale: [2]'), "expected an expression"),
        (("properties:\n", "properties:\n  temperature_c2: {query: X}\n"), "did you mean 'temperature_c'"),
        (
            ("  - read: temperature_c\n", "  - read: temprature_c\n"),
            "the file maps no property 'temprature_c'",
        ),
        (("transport:\n", "transport:\n  kind: http\n"), "write a Python driver for other kinds"),
        (("defaults: {", "defaults: {type: serial, "), "chosen by the lab configuration"),
    ],
)
def test_validation_problems_name_the_place(change: tuple[str, str], expected: str) -> None:
    old, new = change
    assert old in BATH
    assert expected in problems(BATH.replace(old, new))


def test_template_rules() -> None:
    def bad(send: str, params: str = "") -> str:
        return problems(
            f"""
            labmux_driver: 1
            driver: acme.widget
            description: A widget.
            capabilities: []
            extensions:
              commands:
                run:
                  description: Run.
                  risk: low
                  params: {{{params}}}
                  send: {send!r}
            stop: [{{send: HALT}}]
            """
        )

    assert "attribute access" in bad("{x.__class__}", "x_count: {type: integer, description: X.}")
    assert "'!' conversions are not allowed" in bad(
        "{x!r:>999999}", "x_count: {type: integer, description: X.}"
    )
    assert "calling '__import__' is not allowed" in bad("{__import__('os')}")
    assert "calling 'open' is not allowed" in bad("{open('/etc/passwd')}")
    assert "names starting with '_'" in bad("{__builtins__}")
    assert "indexing" in bad("{x_count[0]}", "x_count: {type: integer, description: X.}")
    assert "format ' 1)()' is not allowed" in bad("{(lambda: 1)()}")
    assert "ListComp is not allowed" in bad("{[a for a in b]}")
    assert "format '>999999' is not allowed" in bad(
        "{x_count:>999999}", "x_count: {type: integer, description: X.}"
    )
    assert "is not allowed" in bad("{x_count:{x_count}}", "x_count: {type: integer, description: X.}")
    assert "too large" in bad("{1e300 * 1e300}")
    assert "needs an enum" in bad("{label}", "label: {type: string, description: L.}")
    assert "is true/false" in bad("{flag}", "flag: {type: boolean, description: F.}")
    assert "single '}'" in bad("ab}").lower()
    assert "is empty" in bad("X {}")
    assert "too complicated" in bad("{" + "+".join(["1"] * 40) + "}")


def test_replies_cannot_steer_what_is_sent() -> None:
    message = problems(
        """
        labmux_driver: 1
        driver: acme.widget
        description: A widget.
        capabilities: []
        extensions:
          commands:
            run:
              description: Run.
              risk: low
              steps:
                - {query: "N?", parse: "{n:d}"}
                - {send: "GO {n}"}
                - {send: "GO", when: "n > 1"}
        stop: [{send: HALT}]
        """
    )
    assert message.count("is read from a reply") == 2


def test_scpi_query_rule_is_enforced() -> None:
    text = (DEFINITIONS / "scpi_power_supply.yaml").read_text()
    assert "steps[0].send: 'VOLT?' is a query" in problems(
        text.replace('- send: "VOLT {voltage_v:.4f}"', '- send: "VOLT?"')
    )
    assert "does not end with '?'" in problems(text.replace('query: "OUTP?"', 'query: "OUTP"'))
    assert "contains ';'" in problems(text.replace('send: "OUTP ON"', 'send: "OUTP ON;*OPC"'))


def test_extension_rules() -> None:
    def bad(body: str) -> str:
        with pytest.raises(ConfigurationError) as info:
            extension(body)
        return info.value.message

    assert "is a number without a unit" in bad(
        "description: X.\nparams: {speed: {type: number, description: S.}}\nsend: X"
    )
    assert "the name says the unit is 'rpm'" in bad(
        "description: X.\nparams: {speed_rpm: {type: number, unit: degC, description: S.}}\nsend: X"
    )
    assert "a stop command must be risk: low" in bad("description: X.\nstop: true\nrisk: high\nsend: X")
    assert "a stop command takes no parameters" in bad(
        "description: X.\nstop: true\nrisk: low\nparams: {a_count: {type: integer, description: A.}}\nsend: X"
    )
    assert "'description' is missing" in bad("send: X")
    assert "says nothing to send" in bad("description: X.")
    assert "not one of safe, low, moderate, high" in bad("description: X.\nrisk: extreme\nsend: X")
    assert "cannot be risk: safe" in bad("description: X.\nrisk: safe\nsend: X")
    assert "cannot have preconditions" in bad(
        "description: X.\nstop: true\nrisk: low\nrequire: [{when: 'true', message: never}]\nsend: X"
    )
    cls = extension("description: Do it.\nsend: X")
    dev, _ = device(cls)
    assert dev.commands["run"].risk is Risk.MODERATE  # the default for anything that sends
    # risk: safe needs the protocol's rule for queries, so that labmux can tell the message only asks.
    assert "transport.queries_end_with" in bad("description: Ask it.\nrisk: safe\nquery: X?\nexpect: OK")
    cls = extension(
        "description: Ask it.\nrisk: safe\nquery: X?\nexpect: OK", extra="transport: {queries_end_with: '?'}"
    )
    dev, _ = device(cls)
    assert dev.commands["run"].read_only


#: BATH's set_temperature acknowledges its start ('SO 1') with parse:/verify: instead of expect:.
_START_BY_PARSE = BATH.replace(
    '      - query: "SO 1"\n        expect: "OK"',
    '      - query: "SO 1"\n        parse: "{ack:w}"\n        verify: "ack == \'OK\'"',
)


def test_d1_a_reading_may_not_send_a_start_that_parse_and_verify_acknowledge() -> None:
    """A property equal to the message that starts the instrument would be read unapproved, even under a stop."""
    assert _START_BY_PARSE != BATH
    text = _START_BY_PARSE.replace('query: "RT"', 'query: "SO 1"')
    message = problems(text)
    assert "properties.temperature_c.query" in message and "which acts on the instrument" in message
    # ...and the message says how a real status poll is made a reading.
    assert "say so with read: true on that step (commands.set_temperature.steps[1])" in message
    # A poll of until: counts too, and so does a command that only reads (read_weight runs during a stop).
    poll = BATH.replace(
        '      - query: "SO 1"\n        expect: "OK"',
        "      - until: {query: 'SO 1', parse: '{ack:w}', done: \"ack == 'OK'\", timeout_s: 5}",
    ).replace('query: "RT"', 'query: "SO 1"')
    assert "which acts on the instrument" in problems(poll)


def test_d1_read_true_makes_a_status_poll_a_reading() -> None:
    marked = _START_BY_PARSE.replace("verify: \"ack == 'OK'\"", "verify: \"ack == 'OK'\"\n        read: true")
    cls = define(marked.replace('query: "RT"', 'query: "SO 1"', 1))
    assert cls is not None
    # The claim must hold wherever the message goes: here 'SO 1' is not also sent to act.
    acted = marked.replace('send: "SS{address:02d} {temperature_c:.2f}"', 'send: "SO 1"')
    message = problems(acted)
    assert "steps[1].read" in message and "which is sent there to act on the instrument" in message
    # stop: and on_failure: always act: the marker is refused there.
    assert "every message of stop: and on_failure: counts as acting" in problems(
        BATH.replace('- {query: "SO 0", expect: "OK"}', '- {query: "SO 0", expect: "OK", read: true}')
    )
    assert "remove read:" in problems(
        BATH.replace(
            '  stop_temperature_control:\n    query: "SO 0"',
            '  stop_temperature_control:\n    on_failure: [{query: "SO 0", expect: "OK", read: true}]\n'
            '    query: "SO 0"',
        )
    )


def test_d1_the_rule_for_queries_marks_questions_and_read_only_commands_are_readings() -> None:
    lamp = """
    labmux_driver: 1
    driver: acme.lamp
    description: A lamp.
    transport: {queries_end_with: "?"}
    capabilities: [power_supply]
    commands:
      set_output:
        steps:
          - send: "VOLT {voltage_v:.2f}"
          - send: "CURR {current_limit_a:.2f}"
          - query: "VOLT?"
            parse: "{value:f}"
      enable_output: {send: "OUTP ON"}
      disable_output: {send: "OUTP OFF"}
    properties:
      output_enabled: {query: "OUTP?", map: {"0": false, "1": true}}
      output_voltage_v: {query: "MEAS:VOLT?"}
      output_current_a: {query: "MEAS:CURR?"}
      target_voltage_v: {query: "VOLT?"}
      current_limit_a: {query: "CURR?"}
    stop: [{send: "OUTP OFF"}]
    """
    # The file's own rule says 'VOLT?' only asks, so the property may send what set_output reads back.
    assert define(lamp) is not None
    scale = """
    labmux_driver: 1
    driver: acme.scale
    description: A balance.
    transport:
      defaults: {baudrate: 9600, write_termination: "\\n", read_termination: "\\n"}
    capabilities: [weighing]
    commands:
      tare: {query: "T", expect: "OK"}
      zero: {query: "Z", expect: "OK"}
      read_weight:
        unsupported: [stable_only, timeout_s]
        query: "T"
        parse: "{value:f}"
        result: {weight_g: value, is_stable: "True"}
    properties:
      weight_g: {query: "SI", parse: "{value:f}"}
    stop:
      - {query: "C", expect: "OK"}
    """
    message = problems(scale)
    assert "commands.read_weight.query: 'T' can be the same message as 'T' in commands.tare" in message


def test_d8_a_registered_capability_that_cannot_be_loaded_is_not_called_missing() -> None:
    """The loader and 'labmux spec' name the package and the reason, and never suggest the name itself."""
    from labmux.declarative import capability_outline
    from labmux.registry import registry

    registry.register(
        "capabilities", "test_broken_cap", "no_such_module_anywhere:Cap", origin="evil-labmux 0.0.1"
    )
    registry.register("capabilities", "test_not_a_cap", "labmux.errors:ConfigurationError")
    file = "labmux_driver: 1\ndriver: acme.x\ndescription: X.\ncapabilities: [{}]\n"
    try:
        message = problems(file.format("test_broken_cap"))
        assert "capability 'test_broken_cap' (from evil-labmux 0.0.1) could not be loaded" in message
        assert "there is no capability" not in message and "did you mean 'test_broken_cap'" not in message
        with pytest.raises(ConfigurationError) as info:
            capability_outline("test_broken_cap")
        assert "could not be loaded" in info.value.message and "test_broken_cap" not in (
            info.value.hint or ""
        )
        message = problems(file.format("test_not_a_cap"))
        assert "'test_not_a_cap' is registered as a capability but is not a capability definition" in message
        assert "mistake in the plugin that registers it" in message
        with pytest.raises(ConfigurationError) as info:
            capability_outline("test_not_a_cap")
        assert info.value.hint and "mistake in the plugin" in info.value.hint
        # A real typo still gets its suggestion.
        assert "there is no capability 'weighting'; did you mean 'weighing'" in problems(
            file.format("weighting")
        )
    finally:
        registry.unregister("capabilities", "test_broken_cap")
        registry.unregister("capabilities", "test_not_a_cap")


def test_d2_transport_types_take_registered_names_and_say_what_is_wrong() -> None:
    """types restricts the lab's choice: a plugin's dotted type can be listed, a misspelt one cannot."""
    from labmux.registry import registry

    def with_types(types: str) -> str:
        return BATH.replace("transport:\n", f"transport:\n  types: {types}\n")

    assert define(with_types("[serial, tcp]")).transport_types == ("serial", "tcp")
    registry.register("transports", "acme.subpipe", EmulatedTransport)
    try:
        cls = define(with_types("[serial, acme.subpipe]"))
        assert cls.transport_types == ("serial", "acme.subpipe")
    finally:
        registry.unregister("transports", "acme.subpipe")
    message = problems(with_types("[seriall]"))
    assert "transport.types[0]" in message and "'seriall' is not a registered transport type" in message
    assert "did you mean 'serial'" in message
    message = problems(with_types("[acme.subpipe]"))
    assert "registered once its package is installed" in message
    assert "'http' is not a stream transport" in problems(with_types("[http]"))
    assert "expected a list of transport types" in problems(with_types("serial"))


def test_boolean_keys_get_a_quoting_hint() -> None:
    message = problems(
        BATH.replace("options:\n", "options:\n  on: {type: integer, default: 1, description: X.}\n")
    )
    assert "quote it (unquoted on/off" in message


def test_options_rules() -> None:
    message = problems(
        BATH.replace(
            "options:\n",
            "options:\n  json: {type: integer, default: 1, description: X.}\n"
            "  port_name: {type: string, default: a, description: X.}\n"
            "  speed: {type: integer, default: 500, maximum: 100, description: X.}\n",
        )
    )
    assert "options.json: this name is reserved" in message
    assert "a text option needs an enum or a pattern" in message
    assert "options.speed.default: '500' is not an allowed value" in message


def test_options_are_validated_by_the_device(bath: type[Device]) -> None:
    with pytest.raises(ConfigurationError, match="address"):
        bath("x", transport=EmulatedTransport(ScriptedEmulator({})), options={"address": 100})


# ---------------------------------------------------------------- YAML and data safety


def test_yaml_anchors_aliases_and_bombs_are_refused(tmp_path: Path) -> None:
    bomb = (
        "a: &a [x, x, x, x, x, x, x, x, x]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\nc: [*b, *b, *b, *b]\n"
    )
    path = tmp_path / "bomb.yaml"
    path.write_text(bomb)
    with pytest.raises(ConfigurationError, match="anchors and aliases"):
        load_driver_file(path)


def test_yaml_problems_name_the_line(tmp_path: Path) -> None:
    path = tmp_path / "dup.yaml"
    path.write_text("labmux_driver: 1\ndriver: a.b\ndriver: a.c\n")
    with pytest.raises(ConfigurationError, match="line 3: the key 'driver' appears twice"):
        load_driver_file(path)
    path.write_text("labmux_driver: 1\ndriver: [a\n")
    with pytest.raises(ConfigurationError, match=r"line \d+, column \d+: not valid YAML"):
        load_driver_file(path)
    path.write_text("a: !!python/object/apply:os.system ['true']\n")
    with pytest.raises(ConfigurationError, match="not valid YAML"):
        load_driver_file(path)
    path.write_text("[" * 100 + "]" * 100)
    with pytest.raises(ConfigurationError, match="nested more than"):
        load_driver_file(path)


def test_non_plain_data_is_refused() -> None:
    import datetime

    data = yaml.safe_load(BATH)
    data["vendor"] = datetime.date(2020, 1, 1)
    data["options"][("a", "b")] = {}
    data["extensions"] = {"commands": {1: {}}}
    with pytest.raises(ConfigurationError) as info:
        load_driver(data)
    message = info.value.message
    assert "vendor" in message and "not plain text" in message
    assert "must be text" in message
    looped: dict[str, Any] = yaml.safe_load(BATH)
    looped["options"]["self"] = looped
    with pytest.raises(ConfigurationError, match="refers to itself"):
        load_driver(looped)
    with pytest.raises(ConfigurationError, match="key: value"):
        load_driver(["not", "a", "mapping"])  # type: ignore[arg-type]


def test_file_loading_is_cached_and_reloaded_on_change(tmp_path: Path) -> None:
    path = tmp_path / "bath.yaml"
    path.write_text(BATH)
    first = load_driver_file(path)
    assert load_driver_file(path) is first
    assert first.definition_source == str(path)  # type: ignore[attr-defined]
    path.write_text(BATH.replace("model: TB-100", "model: TB-200"))
    import os

    os.utime(path, ns=(1, 1))
    second = load_driver_file(path)
    assert second is not first and second.model == "TB-200"
    with pytest.raises(ConfigurationError, match="cannot open driver file"):
        load_driver_file(tmp_path / "missing.yaml")
    big = tmp_path / "big.yaml"
    big.write_text("# x\n" * 70_000)
    with pytest.raises(ConfigurationError, match="limited to"):
        load_driver_file(big)


def test_problems_in_a_file_name_the_file(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text(BATH.replace("vendor: ACME", "vendro: ACME"))
    with pytest.raises(ConfigurationError) as info:
        load_driver_file(path)
    assert info.value.message.startswith(f"{path}: 1 problem in the driver definition")
    assert info.value.details["problems"] == ["vendro: unknown key; did you mean 'vendor'?"]


def test_registry_routes_yaml_paths_here(tmp_path: Path) -> None:
    from labmux.registry import resolve_driver

    (tmp_path / "bath.yaml").write_text(BATH)
    assert resolve_driver("./bath.yaml", base_dir=tmp_path).driver == "acme.thermo_bath"


# ---------------------------------------------------------------- the JSON Schema


def test_json_schema_is_valid_and_accepts_every_known_file() -> None:
    schema = driver_json_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for path in SHIPPED:
        errors = list(validator.iter_errors(yaml.safe_load(path.read_text())))
        assert errors == [], (path, [e.message for e in errors])
    for block in doc_examples():
        assert list(validator.iter_errors(yaml.safe_load(block))) == []
    assert list(validator.iter_errors(yaml.safe_load(BATH))) == []
    assert not validator.is_valid({**yaml.safe_load(BATH), "vendro": "x"})


# ---------------------------------------------------------------- the documentation


def doc_examples() -> list[str]:
    text = DOCS.read_text()
    blocks = re.findall(r"```yaml\n(.*?)```", text, flags=re.S)
    return [b for b in blocks if b.startswith("# labmux-driver")]


def test_docs_have_examples_and_every_yaml_block_is_marked() -> None:
    text = DOCS.read_text()
    blocks = re.findall(r"```yaml\n(.*?)```", text, flags=re.S)
    assert len(doc_examples()) >= 3
    unmarked = [b for b in blocks if not b.startswith(("# labmux-driver", "# in lab.yaml"))]
    assert unmarked == []


@pytest.mark.parametrize("index", range(len(doc_examples())))
async def test_docs_examples_load_and_their_checks_pass(index: int) -> None:
    examples = doc_examples()
    cls = load_driver(yaml.safe_load(examples[index]), source=f"docs example {index}")
    results = await run_checks(cls)
    assert all(r.passed for r in results), "\n".join(str(r) for r in results)


def test_docs_mention_every_top_level_key() -> None:
    text = DOCS.read_text()
    for key in driver_json_schema()["properties"]:
        assert f"`{key}" in text, key


# ---------------------------------------------------------------- odds and ends


def test_device_reserved_names_and_bad_capability_shapes() -> None:
    message = problems(
        """
        labmux_driver: 1
        driver: acme.widget
        description: A widget.
        capabilities: [weighing]
        extensions:
          commands:
            stop: {description: X., risk: low, send: X}
        stop: [{send: HALT}]
        """
    )
    assert "extensions.commands.stop: collides with an attribute of labmux.Device" in message
    assert "capability 'weighing' requires" in message


def test_loader_never_uses_eval_exec_or_imports_from_files() -> None:
    source = (ROOT / "src" / "labmux" / "declarative.py").read_text()
    assert re.findall(r"(?<![\w.])(?:eval|exec|compile|__import__|open)\(", source) == []
    for forbidden in ("importlib", "os.environ", "getenv", "yaml.load(text, Loader=yaml.Loader)"):
        assert forbidden not in source, forbidden


def test_the_engine_and_the_drivers_use_only_the_public_api_of_the_core() -> None:
    """No private name imported from labmux, no reach into a private member of Device.

    The core offers what drivers used to reach in for (RESERVED_NAMES, lint_command,
    remove_property, annotate, check_identity); a reach-in would break silently when the core moves.
    """
    import ast

    import labmux.device

    device_tree = ast.parse(Path(labmux.device.__file__).read_text())
    private: set[str] = set()
    for node in ast.walk(device_tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            private.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            private.add(node.name)
    private = {name for name in private if name.startswith("_") and not name.startswith("__")}
    assert {"_commands", "_properties", "_check_identity"} <= private  # the check sees what it should

    sources = [
        ROOT / "src" / "labmux" / "declarative.py",
        *sorted((ROOT / "src/labmux/drivers").glob("*.py")),
    ]
    found = []
    for path in sources:
        tree = ast.parse(path.read_text())
        # A name the file defines or assigns itself is its own, whatever Device calls its members.
        own = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        own |= {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "labmux":
                found += [
                    f"{path.name}:{node.lineno}: imports {a.name}" for a in node.names if a.name[0] == "_"
                ]
            elif isinstance(node, ast.Attribute) and node.attr in private and node.attr not in own:
                found.append(f"{path.name}:{node.lineno}: uses Device.{node.attr}")
    assert found == []
