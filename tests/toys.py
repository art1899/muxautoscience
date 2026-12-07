"""Toy capabilities and devices used by the core tests.

They are deliberately independent of the standard capability library so that
the core can be tested on its own.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict

from labmux import Capability, Device, Escalation, Maturity, Q, Risk, command, prop
from labmux.errors import CommunicationError, DeviceError, InterlockError
from labmux.jobs import report_progress


class Thermal(Capability):
    """Heat something to a target temperature."""

    capability_id = "toy_thermal"

    @command(
        risk=Risk.LOW,
        idempotent=True,
        escalations=[
            Escalation("temperature_c", Risk.HIGH, above=90, reason="scalding hazard above 90 degC")
        ],
    )
    async def set_target_temperature(
        self, temperature_c: Annotated[float, Q("degC", ge=0, le=150, description="Target temperature.")]
    ) -> None:
        """Set the target temperature. Heating starts immediately."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_heating(self) -> None:
        """Switch the heater off."""

    @command(risk=Risk.LOW, optional=True)
    async def calibrate(self) -> None:
        """Run the built-in calibration (not every heater has one)."""

    @prop
    async def temperature_c(self) -> float:
        """Current temperature."""

    @prop
    async def target_temperature_c(self) -> float | None:
        """Target temperature, or null when the heater is off."""


class Mixer(Capability):
    """Mix by shaking."""

    capability_id = "toy_mixer"

    @command(risk=Risk.MODERATE)
    async def start_mixing(
        self,
        speed_rpm: Annotated[float, Q("rpm", ge=100, le=2000, description="Mixing speed.")],
        duration_s: Annotated[float | None, Q("s", gt=0, description="How long to mix.")] = None,
    ) -> None:
        """Start mixing at the given speed, for the given time or until stopped."""

    @command(risk=Risk.SAFE)
    async def describe_program(
        self, program: Annotated[int, Q("1", description="Number of the stored program.")] = 1
    ) -> dict[str, Any]:
        """Look up a stored program without running it."""

    @command(risk=Risk.MODERATE, long_running=True)
    async def run_program(
        self, steps: Annotated[int, Q("1", ge=1, le=100, description="Number of steps.")] = 5
    ) -> dict[str, Any]:
        """Run a stored program step by step; cancellable."""

    @command(risk=Risk.MODERATE, timeout_s=0.2)
    async def home(self) -> None:
        """Find the home position (not interruptible; has a hard time limit)."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_mixing(self) -> None:
        """Stop mixing."""

    @prop(unit="rpm")
    async def speed_rpm(self) -> float:
        """Current speed."""

    @prop
    async def lid_closed(self) -> bool:
        """Whether the lid is closed."""


class ToyOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ambient_c: float = 22.0
    step_s: float = 0.02


class _HeaterShakerWorks(Device):
    """The workings of the pretend heater-shakers below (no capability of its own)."""

    vendor = "Toys Inc."
    model = "HS-1"
    maturity = Maturity.VERIFIED
    Options = ToyOptions
    limits = {"set_target_temperature": {"temperature_c": {"max": 120}}}

    def setup(self) -> None:
        self.temperature = self.options.ambient_c
        self.target: float | None = None
        self.speed = 0.0
        self.lid = True
        self.stops = 0
        self.fail_next: Exception | None = None
        self.home_delay = 0.0
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def identify(self) -> dict[str, Any]:
        return {"serial": "TOY-0001"}

    async def stop(self) -> None:
        self.stops += 1
        self.target = None
        self.speed = 0.0

    async def precheck(self, command: str, params: Any) -> None:
        if command in ("start_mixing", "run_program") and not self.lid:
            raise InterlockError("the lid is open", hint="Close the lid first.")

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc

    async def set_target_temperature(self, temperature_c: float) -> None:
        self.calls.append(("set_target_temperature", {"temperature_c": temperature_c}))
        self._maybe_fail()
        self.target = temperature_c
        self.temperature = temperature_c

    async def stop_heating(self) -> None:
        self.calls.append(("stop_heating", {}))
        self.target = None

    async def temperature_c(self) -> float:
        return self.temperature

    async def target_temperature_c(self) -> float | None:
        return self.target

    async def start_mixing(self, speed_rpm: float, duration_s: float | None = None) -> None:
        self.calls.append(("start_mixing", {"speed_rpm": speed_rpm, "duration_s": duration_s}))
        self._maybe_fail()
        self.speed = speed_rpm

    async def describe_program(self, program: int = 1) -> dict[str, Any]:
        return {"program": program, "steps": 5}

    async def run_program(self, steps: int = 5) -> dict[str, Any]:
        self.calls.append(("run_program", {"steps": steps}))
        self.speed = 500.0
        try:
            for n in range(steps):
                report_progress((n + 1) / steps, f"step {n + 1} of {steps}")
                await asyncio.sleep(self.options.step_s)
        finally:
            self.speed = 0.0
        return {"steps_done": steps}

    async def home(self) -> None:
        self.calls.append(("home", {}))
        await asyncio.sleep(self.home_delay)

    async def stop_mixing(self) -> None:
        self.calls.append(("stop_mixing", {}))
        self.speed = 0.0

    async def speed_rpm(self) -> float:
        return self.speed

    async def lid_closed(self) -> bool:
        return self.lid

    @command(risk=Risk.HIGH)
    async def self_destruct(self, confirm: bool = False) -> str:
        """A device-specific command that is always high risk."""
        self.calls.append(("self_destruct", {"confirm": confirm}))
        return "boom"

    @prop
    async def firmware(self) -> str:
        """Firmware version."""
        return "1.2.3"


class ToyHeaterShaker(_HeaterShakerWorks, Thermal, Mixer):
    """A pretend heater-shaker for tests."""

    driver = "toy.heater_shaker"


class SiteThermal(Capability):
    """Heat something to a target temperature.

    :class:`Thermal` with property names that no standard capability uses.  A lab built from a
    configuration lints the capabilities of its drivers against the standard library and refuses
    one that shares a member name with it (Thermal: temperature_c, target_temperature_c).
    """

    capability_id = "toy_site_thermal"

    @command(
        risk=Risk.LOW,
        idempotent=True,
        escalations=[
            Escalation("temperature_c", Risk.HIGH, above=90, reason="scalding hazard above 90 degC")
        ],
    )
    async def set_target_temperature(
        self, temperature_c: Annotated[float, Q("degC", ge=0, le=150, description="Target temperature.")]
    ) -> None:
        """Set the target temperature. Heating starts immediately."""

    @command(risk=Risk.LOW, stop=True)
    async def stop_heating(self) -> None:
        """Switch the heater off."""

    @command(risk=Risk.LOW, optional=True)
    async def calibrate(self) -> None:
        """Run the built-in calibration (not every heater has one)."""

    @prop
    async def block_temperature_c(self) -> float:
        """Current temperature of the block."""

    @prop
    async def block_target_c(self) -> float | None:
        """Target temperature, or null when the heater is off."""


class SiteHeaterShaker(_HeaterShakerWorks, SiteThermal, Mixer):
    """A pretend heater-shaker whose capabilities pass the lint a lab built from a configuration applies."""

    driver = "toy.heater_shaker"

    async def block_temperature_c(self) -> float:
        return await self.temperature_c()

    async def block_target_c(self) -> float | None:
        return await self.target_temperature_c()


class Scale(Capability):
    """Weigh things."""

    capability_id = "toy_scale"

    @command(risk=Risk.SAFE)
    async def weigh(self) -> dict[str, Any]:
        """Take a reading."""

    @command(risk=Risk.LOW, idempotent=True)
    async def tare(self) -> None:
        """Zero the scale."""

    @prop
    async def mass_g(self) -> float:
        """Current reading."""


class ToyScale(Device, Scale):
    """A pretend balance."""

    driver = "toy.scale"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.mass = 12.5
        self.broken = False
        self.unreachable = False

    async def stop(self) -> None:
        if self.unreachable:
            await asyncio.sleep(3600)

    async def weigh(self) -> dict[str, Any]:
        if self.broken:
            raise DeviceError("EL: overload", device_code="EL")
        return {"mass_g": self.mass, "stable": True}

    async def tare(self) -> None:
        if self.broken:
            raise CommunicationError("no reply")
        self.mass = 0.0

    async def mass_g(self) -> float:
        if self.broken:
            raise DeviceError("sensor fault")
        return self.mass


class SiteScale(Capability):
    """Weigh things (:class:`Scale` with a name for taring that no standard capability uses)."""

    capability_id = "toy_site_scale"

    @command(risk=Risk.SAFE)
    async def weigh(self) -> dict[str, Any]:
        """Take a reading."""

    @command(risk=Risk.LOW, idempotent=True)
    async def tare_scale(self) -> None:
        """Zero the scale."""

    @prop
    async def mass_g(self) -> float:
        """Current reading."""


class SiteToyScale(Device, SiteScale):
    """A pretend balance whose capability passes the lint a lab built from a configuration applies."""

    driver = "toy.scale"
    maturity = Maturity.VERIFIED

    def setup(self) -> None:
        self.mass = 12.5

    async def stop(self) -> None:
        return None

    async def weigh(self) -> dict[str, Any]:
        return {"mass_g": self.mass, "stable": True}

    async def tare_scale(self) -> None:
        self.mass = 0.0

    async def mass_g(self) -> float:
        return self.mass


class SiteToyPrototype(SiteToyScale):
    """A driver nobody has tried on real hardware yet."""

    driver = "toy.prototype"
    maturity = Maturity.EXPERIMENTAL


class Lid(Capability):
    """A lockable lid."""

    capability_id = "toy_lid"

    @command(
        risk=Risk.MODERATE,
        always_confirm=True,
        checks=("The rotor has stopped", "Nobody is reaching into the chamber"),
    )
    async def unlock_lid(self) -> None:
        """Release the lid lock."""

    @command(risk=Risk.MODERATE)
    async def pulse(self, duration_s: Annotated[float, Q("s", gt=0, le=30)] = 1.0) -> dict[str, Any]:
        """Spin briefly."""

    @prop
    async def lid_locked(self) -> bool:
        """Whether the lid is locked."""


class ToyCentrifuge(Device, Lid):
    """A pretend centrifuge whose lid lock always needs a person."""

    driver = "toy.centrifuge"
    maturity = Maturity.COMMUNITY

    def setup(self) -> None:
        self.locked = True
        self.pulses = 0
        self.reply: Any = None

    async def identify(self) -> dict[str, Any]:
        return {"serial": "CF-42", "model": "Spin 9"}

    async def stop(self) -> None:
        return None

    async def unlock_lid(self) -> None:
        self.locked = False

    async def pulse(self, duration_s: float = 1.0) -> dict[str, Any]:
        self.pulses += 1
        return {"pulses": self.pulses, "reply": self.reply}

    async def lid_locked(self) -> bool:
        return self.locked


class ToyPrototype(ToyScale):
    """A driver nobody has tried on real hardware yet."""

    driver = "toy.prototype"
    maturity = Maturity.EXPERIMENTAL
