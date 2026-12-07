"""The parts of a command's contract beyond its parameter types.

Constraints between parameters, opt-in commands, parameters an instrument
does not offer, units inside structured values, and results that are checked
against what the command promised.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, NotRequired

import pytest
from pydantic import ConfigDict
from typing_extensions import TypedDict

from labmux import (
    AtLeastOneOf,
    AtMostOneOf,
    CallContext,
    Capability,
    Device,
    ExactlyOneOf,
    Lab,
    Maturity,
    Q,
    Risk,
    command,
    prop,
    run_for,
)
from labmux.config import build_lab
from labmux.errors import ConfigurationError, DriverError, InvalidParametersError, UnknownCommandError
from labmux.jobs import JobState
from labmux.model import CommandSpec, Constraint, Escalation
from labmux.registry import Registry

pytestmark = pytest.mark.anyio


class SpinOutcome(TypedDict):
    """What a run reached."""

    __pydantic_config__ = ConfigDict(extra="allow")  # type: ignore[misc]

    elapsed_s: float
    reached_rcf_xg: NotRequired[float | None]


class Stage(TypedDict):
    """One stage of a profile."""

    __pydantic_config__ = ConfigDict(extra="forbid")  # type: ignore[misc]

    temperature_c: Annotated[float, Q(ge=0, le=110)]
    hold_s: Annotated[float, Q(ge=0)]
    repeat_count: NotRequired[int]


class Spinner(Capability):
    """Spin things."""

    capability_id = "toy_spinner"

    @command(
        risk=Risk.MODERATE,
        constraints=[ExactlyOneOf("rcf_xg", "speed_rpm"), AtMostOneOf("brake_pct", "coast")],
        escalations=[Escalation("rcf_xg", Risk.HIGH, above=6000, reason="high force")],
    )
    async def spin(
        self,
        duration_s: Annotated[float, Q(gt=0)],
        rcf_xg: Annotated[float | None, Q(gt=0)] = None,
        speed_rpm: Annotated[float | None, Q(gt=0)] = None,
        brake_pct: Annotated[float | None, Q(ge=0, le=100)] = None,
        coast: bool | None = None,
    ) -> SpinOutcome:
        """Spin for a time, at a force or at a speed."""

    @command(risk=Risk.LOW, constraints=[AtLeastOneOf("co2_pct", "o2_pct")])
    async def set_gas(
        self,
        co2_pct: Annotated[float | None, Q(ge=0, le=20)] = None,
        o2_pct: Annotated[float | None, Q(ge=0, le=21)] = None,
    ) -> None:
        """Set one or both gas setpoints."""

    @command(risk=Risk.MODERATE)
    async def run_profile(self, stages: Annotated[list[Stage], Q(description="Stages, in order.")]) -> None:
        """Run a temperature profile."""

    @command(risk=Risk.LOW)
    async def read_scan(
        self,
        wavelengths_nm: Annotated[
            list[Annotated[float, Q(ge=200, le=1000)]], Q("nm", min_items=1, max_items=8)
        ],
    ) -> dict[str, dict[str, float]]:
        """Read at several wavelengths."""

    @command(risk=Risk.HIGH, always_confirm=True, opt_in=True)
    async def send_raw(self, text: str) -> str:
        """Send a raw string to the instrument."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_spin(self) -> None:
        """Brake to rest."""

    @prop
    async def rotor_speed_rpm(self) -> float:
        """Current rotor speed."""


class ToySpinner(Device, Spinner):
    """A pretend centrifuge that cannot brake by percentage."""

    driver = "toy.spinner"
    maturity = Maturity.VERIFIED
    unsupported_params = {"spin": ["brake_pct"]}

    def setup(self) -> None:
        self.outcome: Any = {"elapsed_s": 1.5, "reached_rcf_xg": 100.0, "vendor_note": "ok"}
        self.speed: Any = 0.0
        self.seen: dict[str, Any] = {}

    async def stop(self) -> None:
        self.speed = 0.0

    async def spin(
        self,
        duration_s: float,
        rcf_xg: float | None = None,
        speed_rpm: float | None = None,
        brake_pct: float | None = None,
        coast: bool | None = None,
    ) -> SpinOutcome:
        self.seen = {
            "duration_s": duration_s,
            "rcf_xg": rcf_xg,
            "speed_rpm": speed_rpm,
            "brake_pct": brake_pct,
        }
        result: SpinOutcome = self.outcome
        return result

    async def set_gas(self, co2_pct: float | None = None, o2_pct: float | None = None) -> None:
        self.seen = {"co2_pct": co2_pct, "o2_pct": o2_pct}

    async def run_profile(self, stages: list[Stage]) -> None:
        self.seen = {"stages": stages}

    async def read_scan(self, wavelengths_nm: list[float]) -> dict[str, dict[str, float]]:
        return {"absorbance_au": {"A1": 0.5}}

    async def send_raw(self, text: str) -> str:
        return text.upper()

    async def stop_spin(self) -> None:
        self.speed = 0.0

    async def rotor_speed_rpm(self) -> float:
        speed: float = self.speed
        return speed


@pytest.fixture
async def device() -> ToySpinner:
    spinner = ToySpinner("cf_1")
    await spinner.connect()
    return spinner


# -- constraints ---------------------------------------------------------------


async def test_alternatives_are_published_and_enforced(device: ToySpinner) -> None:
    spec = device.commands["spin"]
    assert spec.to_dict()["constraints"] == [{"exactly_one_of": ["rcf_xg", "speed_rpm"]}]
    await device.invoke("spin", {"duration_s": 60, "rcf_xg": 300})
    assert device.seen["rcf_xg"] == 300
    assert device.seen["speed_rpm"] is None
    with pytest.raises(InvalidParametersError, match=r"exactly one of rcf_xg, speed_rpm \(got both\)"):
        await device.invoke("spin", {"duration_s": 60, "rcf_xg": 300, "speed_rpm": 2000})
    with pytest.raises(InvalidParametersError, match="got none of them") as caught:
        await device.invoke("spin", {"duration_s": 60})
    assert caught.value.details["constraints"] == [{"exactly_one_of": ["rcf_xg", "speed_rpm"]}]
    # An explicit null is "not given".
    with pytest.raises(InvalidParametersError, match="got none of them"):
        await device.invoke("spin", {"duration_s": 60, "rcf_xg": None})


async def test_at_least_one_of(device: ToySpinner) -> None:
    await device.invoke("set_gas", {"co2_pct": 5})
    await device.invoke("set_gas", {"co2_pct": 5, "o2_pct": 5})
    with pytest.raises(InvalidParametersError, match="at least one of co2_pct, o2_pct"):
        await device.invoke("set_gas", {})


def test_constraint_rules() -> None:
    assert AtMostOneOf("a", "b").violation({"a": 1, "b": 2}) == "give at most one of a, b (got a, b)"
    assert AtMostOneOf("a", "b").violation({"a": 1}) is None
    assert ExactlyOneOf("a").violation({}) == "a is required"
    assert Constraint.from_dict({"exactly_one_of": ["a", "b"]}) == ExactlyOneOf("a", "b")
    with pytest.raises(ConfigurationError, match="unknown constraint"):
        Constraint("one_of", ("a",))
    with pytest.raises(ConfigurationError, match="distinct"):
        ExactlyOneOf("a", "a")


def test_a_constraint_must_name_optional_parameters() -> None:
    # Caught where the capability is written (WP4b).
    with pytest.raises(ConfigurationError, match="must therefore be optional"):

        class Wrong(Capability):
            """Wrong."""

            capability_id = "toy_wrong"

            @command(risk=Risk.LOW, constraints=[ExactlyOneOf("a", "b")])
            async def act(self, a: float, b: float | None = None) -> None:
                """Act."""


# -- parameters an instrument does not offer -------------------------------------


async def test_unsupported_parameters_vanish_from_the_schema(device: ToySpinner) -> None:
    spec = device.commands["spin"]
    assert "brake_pct" not in spec.params["properties"]
    # The rule that mentioned it shrinks with it.
    assert [c.to_dict() for c in spec.constraints] == [{"exactly_one_of": ["rcf_xg", "speed_rpm"]}]
    with pytest.raises(InvalidParametersError, match="unknown parameter 'brake_pct'"):
        await device.invoke("spin", {"duration_s": 5, "rcf_xg": 100, "brake_pct": 50})
    await device.invoke("spin", {"duration_s": 5, "rcf_xg": 100})
    assert device.seen["brake_pct"] is None


def test_unsupported_parameters_must_exist_and_be_optional() -> None:
    # Checked where the class is written (WP4b).
    with pytest.raises(ConfigurationError, match="required parameter"):

        class NoDuration(ToySpinner):
            """Cannot be built."""

            unsupported_params = {"spin": ["duration_s"]}

    with pytest.raises(ConfigurationError, match="unknown parameter 'brake'"):

        class Typo(ToySpinner):
            """Cannot be built."""

            unsupported_params = {"spin": ["brake"]}

    class AlternativeGone(ToySpinner):
        """Only speed is left, so it becomes mandatory."""

        unsupported_params = {"spin": ["rcf_xg"]}

    only_speed = AlternativeGone("x")
    assert only_speed.commands["spin"].escalations == ()
    with pytest.raises(InvalidParametersError, match="speed_rpm is required"):
        only_speed.resolve("spin", {"duration_s": 5})


# -- opt-in commands -------------------------------------------------------------


async def test_opt_in_commands_are_off_until_enabled(device: ToySpinner) -> None:
    assert "send_raw" not in device.commands
    assert "send_raw" not in device.descriptor().to_dict()["commands"]
    assert list(device.disabled_commands) == ["send_raw"]
    with pytest.raises(UnknownCommandError, match="switched off") as caught:
        await device.invoke("send_raw", {"text": "x"})
    assert "operator" in (caught.value.hint or "")

    device.enable_commands(["send_raw"])
    assert device.commands["send_raw"].opt_in
    assert device.descriptor().to_dict()["commands"]["send_raw"]["opt_in"] is True
    assert await device.invoke("send_raw", {"text": "abc"}) == "ABC"
    with pytest.raises(ConfigurationError, match="no opt-in command 'spin_up'"):
        device.enable_commands(["spin_up"])
    with pytest.raises(ConfigurationError, match="always available"):
        device.enable_commands(["spin"])


class _RawLine(Capability):
    """Talk to the instrument in its own words.

    For labs built from a configuration, which lint their drivers' capabilities against the standard
    library and refuse one that breaks its rules (Spinner does: fix list H10).
    """

    capability_id = "toy_raw_line"

    @command(risk=Risk.HIGH, always_confirm=True, opt_in=True)
    async def send_raw(self, text: Annotated[str, Q(description="What to send.")]) -> str:
        """Send a raw string to the instrument."""

    @command(risk=Risk.LOW, idempotent=True)
    async def clear_line(self) -> None:
        """Discard what the instrument has not read yet."""

    @prop
    async def line_open(self) -> bool:
        """Whether the line to the instrument is open."""


class _RawLineDevice(Device, _RawLine):
    """A pretend instrument with an opt-in raw line."""

    driver = "toy.raw_line"
    maturity = Maturity.VERIFIED

    async def stop(self) -> None:
        return None

    async def send_raw(self, text: str) -> str:
        return text

    async def clear_line(self) -> None:
        return None

    async def line_open(self) -> bool:
        return True


async def test_the_lab_configuration_enables_opt_in_commands(tmp_path: Any) -> None:
    registry = Registry(load_entry_points=False)
    registry.register("drivers", "toy.raw_line", _RawLineDevice)
    config = {
        "state_dir": str(tmp_path),
        "devices": {
            "cf_1": {
                "driver": "toy.raw_line",
                "enable": ["send_raw"],
                "limits": {"send_raw": {"text": {"allowed": ["*IDN?"]}}},
            },
            "cf_2": {"driver": "toy.raw_line"},
        },
    }
    lab = build_lab(config, registry=registry)
    assert "send_raw" in lab.device("cf_1").commands
    assert "send_raw" not in lab.device("cf_2").commands
    answers: list[str] = []

    async def approver(request: Any) -> Any:
        from labmux.safety.approval import ApprovalDecision

        answers.append(request.render())
        return ApprovalDecision(True, "pat", "test")

    async with lab:
        ctx = CallContext(actor="pat", approver=approver, approver_trust="operator")
        job = await lab.execute("cf_1", "send_raw", {"text": "*IDN?"}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert job.result == "*IDN?"
        assert len(answers) == 1  # high risk and always_confirm: a person was asked
        with pytest.raises(InvalidParametersError):
            await lab.execute("cf_1", "send_raw", {"text": "RESET"}, ctx=ctx)
        with pytest.raises(UnknownCommandError, match="switched off"):
            await lab.execute("cf_2", "send_raw", {"text": "*IDN?"}, ctx=ctx)
    started = next(r for r in lab.audit.recent(50) if r["event"] == "lab.started")
    assert started["devices"]["cf_1"]["opt_in_enabled"] == ["send_raw"]
    assert started["devices"]["cf_2"]["opt_in_enabled"] is None

    with pytest.raises(ConfigurationError, match="always available"):
        build_lab(
            {"devices": {"cf_1": {"driver": "toy.raw_line", "enable": ["clear_line"]}}}, registry=registry
        )


def test_a_stop_command_cannot_be_opt_in_or_reclassified() -> None:
    with pytest.raises(ConfigurationError, match="stop command"):
        command(risk=Risk.LOW, stop=True, opt_in=True)
    spinner = ToySpinner("x")
    with pytest.raises(ConfigurationError, match="stop command; its risk cannot be changed"):
        spinner.apply_overrides(risks={"stop_spin": "high"})
    assert spinner.apply_overrides(risks={"stop_spin": "low"}) == []


# -- results and readings are checked ----------------------------------------------


async def test_results_are_checked_against_what_the_command_declares(device: ToySpinner) -> None:
    result = await device.invoke("spin", {"duration_s": 5, "rcf_xg": 100})
    # Declared fields are coerced to their types; a driver's own extras are kept.
    assert result == {"elapsed_s": 1.5, "reached_rcf_xg": 100.0, "vendor_note": "ok"}
    device.outcome = {"elapsed": 1.5}
    with pytest.raises(DriverError, match=r"elapsed_s: Field required") as caught:
        await device.invoke("spin", {"duration_s": 5, "rcf_xg": 100})
    assert "probably acted" in (caught.value.hint or "")
    device.outcome = {"elapsed_s": "soon"}
    with pytest.raises(DriverError, match="elapsed_s"):
        await device.invoke("spin", {"duration_s": 5, "rcf_xg": 100})


async def test_property_values_are_checked(device: ToySpinner) -> None:
    device.speed = 1200
    assert await device.read("rotor_speed_rpm") == 1200.0
    device.speed = "fast"
    with pytest.raises(DriverError, match="rotor_speed_rpm"):
        await device.read("rotor_speed_rpm")
    readings = await device.read_all()
    assert readings["rotor_speed_rpm"]["error"]["code"] == "driver_error"


async def test_results_of_data_driven_commands_are_checked() -> None:
    class Bare(Device):
        """A device assembled at run time."""

        def setup(self) -> None:
            self.reply: Any = {"weight_g": 1.25}
            self.add_command(
                CommandSpec(
                    name="read_weight",
                    description="Read the weight.",
                    params={
                        "type": "object",
                        "properties": {},
                        "required": [],
                        "additionalProperties": False,
                    },
                    risk=Risk.SAFE,
                    result={
                        "type": "object",
                        "properties": {"weight_g": {"type": "number", "x-unit": "g"}},
                        "required": ["weight_g"],
                    },
                ),
                self._read,
            )

        async def _read(self, params: dict[str, Any]) -> Any:
            return self.reply

    bare = Bare("b")
    await bare.connect()
    assert await bare.invoke("read_weight") == {"weight_g": 1.25}
    bare.reply = {"weight_g": "heavy"}
    with pytest.raises(DriverError, match="weight_g: 'heavy' is not of type 'number'"):
        await bare.invoke("read_weight")
    bare.reply = {}
    with pytest.raises(DriverError, match="'weight_g' is a required property"):
        await bare.invoke("read_weight")


# -- units inside structured values ----------------------------------------------


def test_units_reach_into_structures() -> None:
    device = ToySpinner("x")
    stages = device.commands["run_profile"].params["properties"]["stages"]
    step = stages["items"]["properties"]
    assert step["temperature_c"]["x-unit"] == "degC"
    assert step["hold_s"]["x-unit"] == "s"
    assert step["repeat_count"]["x-unit"] == "1"
    assert stages["items"]["additionalProperties"] is False

    scan = device.commands["read_scan"]
    assert scan.units() == {"wavelengths_nm": "nm"}
    assert scan.ranges() == {"wavelengths_nm": "each 200 to 1000 nm"}
    assert scan.result is not None
    assert device.commands["spin"].result is not None
    assert device.commands["spin"].result["properties"]["elapsed_s"]["x-unit"] == "s"
    assert device.commands["spin"].result["properties"]["reached_rcf_xg"]["x-unit"] == "xg"


async def test_limits_on_a_list_apply_to_its_elements(device: ToySpinner) -> None:
    device.apply_overrides(limits={"read_scan": {"wavelengths_nm": {"min": 400, "max": 700}}})
    await device.invoke("read_scan", {"wavelengths_nm": [450, 600]})
    with pytest.raises(InvalidParametersError, match="below the minimum of 400"):
        await device.invoke("read_scan", {"wavelengths_nm": [450, 300]})
    device.apply_overrides(limits={"read_scan": {"wavelengths_nm": {"allowed": [450, 600]}}})
    with pytest.raises(InvalidParametersError, match="not one of"):
        await device.invoke("read_scan", {"wavelengths_nm": [500]})


def test_a_range_on_a_list_is_a_mistake_caught_at_definition() -> None:
    with pytest.raises(ConfigurationError, match="list or mapping with a numeric range"):

        class Wrong(Capability):
            """Wrong."""

            capability_id = "toy_wrong_list"

            @command(risk=Risk.LOW)
            async def scan(self, wavelengths_nm: Annotated[list[float], Q(ge=200)]) -> None:
                """Scan."""


async def test_list_lengths_are_enforced(device: ToySpinner) -> None:
    with pytest.raises(InvalidParametersError):
        await device.invoke("read_scan", {"wavelengths_nm": []})
    with pytest.raises(InvalidParametersError):
        await device.invoke("read_scan", {"wavelengths_nm": [300.0] * 9})


async def test_structured_parameters_reject_unknown_fields(device: ToySpinner) -> None:
    await device.invoke("run_profile", {"stages": [{"temperature_c": 95, "hold_s": 30}]})
    assert device.seen["stages"] == [{"temperature_c": 95.0, "hold_s": 30.0}]
    with pytest.raises(InvalidParametersError):
        await device.invoke("run_profile", {"stages": [{"temperature_c": 95, "hold_s": 30, "ramp": 2}]})


# -- timed operations ---------------------------------------------------------------


async def test_run_for_ends_the_operation_when_time_is_up() -> None:
    ended: list[str] = []

    async def end() -> None:
        ended.append("stopped")

    waited = await run_for(0.05, then=end, tick_s=0.01)
    assert waited == pytest.approx(0.05)
    assert ended == ["stopped"]


async def test_run_for_ends_the_operation_when_cancelled() -> None:
    ended: list[str] = []

    async def end() -> None:
        await asyncio.sleep(0.01)
        ended.append("stopped")

    task = asyncio.ensure_future(run_for(30, then=end, tick_s=0.01))
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended == ["stopped"]


async def test_run_for_reports_progress_to_the_job() -> None:
    class Timed(Device):
        """A device with a timed command."""

        maturity = Maturity.VERIFIED

        def setup(self) -> None:
            self.running = False

        async def stop(self) -> None:
            self.running = False

        @command(risk=Risk.LOW, long_running=True)
        async def shake(self, duration_s: Annotated[float, Q(gt=0)]) -> None:
            """Shake for a while."""
            self.running = True
            await run_for(duration_s, then=self.stop, what="shaking", tick_s=0.01)

    lab = Lab("timed")
    timed = Timed("t")
    lab.add_device(timed)
    async with lab:
        job = await lab.submit("t", "shake", {"duration_s": 30})  # still shaking when it is looked at
        async with asyncio.timeout(10):
            while job.progress is None:  # the first tick
                await asyncio.sleep(0.005)
        assert timed.running
        assert 0 < job.progress < 1
        assert "shaking" in job.message
        await lab.cancel(job.id)
        await job.wait(1)
        assert job.state is JobState.CANCELLED
        assert not timed.running
