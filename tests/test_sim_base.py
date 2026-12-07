"""SimDevice: the per-mixin hooks that let simulated capabilities compose."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from labmux.capability import Capability, command, prop
from labmux.errors import InterlockError
from labmux.model import Risk
from labmux.sim.base import SimDevice

pytestmark = pytest.mark.anyio


class Lamp(Capability):
    """A lamp that can be switched on."""

    capability_id = "test_lamp"

    @command(risk=Risk.LOW)
    async def lamp_on(self) -> None:
        """Switch the lamp on."""

    @command(risk=Risk.LOW, stop=True)
    async def lamp_off(self) -> None:
        """Switch the lamp off."""

    @prop
    async def lamp_lit(self) -> bool:
        """Whether the lamp is on."""


class Shutter(Capability):
    """A shutter in front of the lamp."""

    capability_id = "test_shutter"

    @command(risk=Risk.LOW)
    async def open_shutter(self) -> None:
        """Open the shutter."""

    @prop
    async def shutter_open(self) -> bool:
        """Whether the shutter is open."""


class SimLamp(Lamp):
    """Simulated lamp.  Simulation state: ``sim_lamp_lit``, ``sim_lamp_cover_closed``, ``sim_lamp_connects``."""

    def sim_init(self) -> None:
        self.sim_lamp_lit = False
        self.sim_lamp_cover_closed = True
        self.sim_lamp_connects = 0

    async def sim_connect(self) -> None:
        self.sim_lamp_connects += 1

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "lamp_on" and not self.sim_lamp_cover_closed:
            raise InterlockError("the lamp cover is open", hint="Close the cover, then switch the lamp on.")

    async def sim_stop(self) -> None:
        self.sim_lamp_lit = False

    async def lamp_on(self) -> None:
        self.sim_lamp_lit = True

    async def lamp_off(self) -> None:
        self.sim_lamp_lit = False

    async def lamp_lit(self) -> bool:
        return self.sim_lamp_lit


class SimShutter(Shutter):
    """Simulated shutter.  Simulation state: ``sim_shutter_open``, ``sim_shutter_connects``."""

    def sim_init(self) -> None:
        self.sim_shutter_open = False
        self.sim_shutter_connects = 0

    async def sim_connect(self) -> None:
        self.sim_shutter_connects += 1

    async def open_shutter(self) -> None:
        self.sim_shutter_open = True

    async def shutter_open(self) -> bool:
        return self.sim_shutter_open


class Projector(SimLamp, SimShutter, SimDevice):
    """Test projector: a lamp behind a shutter."""

    driver = "test.projector"

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        await super().precheck(command, params)
        if command == "open_shutter" and not self.sim_lamp_lit:
            raise InterlockError("the lamp is off", hint="Switch the lamp on with lamp_on first.")


async def test_every_mixin_is_asked_before_a_command_runs() -> None:
    device = Projector("p1")
    await device.precheck("lamp_on", {})
    device.sim_lamp_cover_closed = False
    with pytest.raises(InterlockError, match="cover is open"):
        await device.precheck("lamp_on", {})
    # Other commands are not held back by that mixin's interlock.
    device.sim_lamp_lit = True
    await device.precheck("open_shutter", {})


async def test_an_instrument_adds_interlocks_between_its_capabilities() -> None:
    device = Projector("p1")
    with pytest.raises(InterlockError, match="lamp is off") as caught:
        await device.precheck("open_shutter", {})
    assert caught.value.hint is not None and "lamp_on" in caught.value.hint
    await device.connect()
    await device.invoke("lamp_on", {})
    await device.precheck("open_shutter", {})
    await device.disconnect()


async def test_every_mixin_hears_about_each_connection() -> None:
    device = Projector("p1")
    await device.connect()
    await device.disconnect()
    await device.connect()
    assert (device.sim_lamp_connects, device.sim_shutter_connects) == (2, 2)
    await device.disconnect()
