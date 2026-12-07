"""Building blocks for simulated devices.

A simulated device is an ordinary :class:`~labmux.device.Device` whose
"hardware" is a small model that evolves with (simulated) time.  It is put
together from *simulated capability implementations*: mixin classes that each
implement one standard capability::

    class SimShaking(Shaking):
        def sim_init(self) -> None:          # create this mixin's state
            self.sim_shake_rpm = 0.0

        async def sim_stop(self) -> None:    # this mixin's part of the safe state
            self.sim_shake_rpm = 0.0

        async def start_shaking(self, speed_rpm): ...

    class SimHeaterShaker(SimTemperatureControl, SimShaking, SimDevice):
        '''Simulated heater-shaker.'''
        driver = "sim.heater_shaker"

:class:`SimDevice` calls every mixin's ``sim_init`` at construction and every
``sim_stop`` on :meth:`stop`, so mixins compose without knowing each other.
The convention that makes this safe: all of a mixin's state lives in
attributes named ``sim_<something>`` (with a word of its capability in the
name), created in ``sim_init``.  Mixins end up in one object, next to the
commands and properties of every capability; the prefix keeps their state out
of each other's way and out of the way of those names.
Two more optional hooks work the same way: ``async def sim_precheck(self,
command, params)`` - this mixin's own interlocks, raised before the command
runs (and before anyone is asked to approve it), exactly as a real driver's
``precheck`` would (stop commands are not put to it: nothing refuses a stop)
- and ``async def sim_connect(self)``, called each time the device connects.  A composed instrument adds the interlocks *between* its
capabilities by overriding ``precheck`` and calling ``await
super().precheck(command, params)`` first.
Mixins registered under the ``labmux.simulators`` plugin group are also what
generic twins of real drivers are built from (:mod:`labmux.sim.twin`).
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from labmux.device import Device
from labmux.model import Maturity

__all__ = ["SimClock", "SimDevice", "SimOptions"]


class SimClock:
    """Simulated time, optionally running faster than real time.

    Simulated processes (a block heating up, a centrifuge run) take their
    physical duration divided by ``speed``.  With ``speed=60`` a ten-minute
    incubation finishes in ten seconds.
    """

    def __init__(self, speed: float = 1.0) -> None:
        if speed <= 0:
            raise ValueError("clock speed must be positive")
        self.speed = speed
        self._origin = time.monotonic()

    def now(self) -> float:
        """Simulated seconds since the clock was created."""
        return (time.monotonic() - self._origin) * self.speed

    async def sleep(self, seconds: float) -> None:
        """Wait for ``seconds`` of simulated time."""
        await asyncio.sleep(max(0.0, seconds) / self.speed)


class SimOptions(BaseModel):
    """Options shared by every simulated device."""

    model_config = ConfigDict(extra="forbid")

    #: Run simulated processes this many times faster than real time.
    time_scale: float = Field(default=1.0, gt=0, le=100_000)
    #: Seed for measurement noise; set it for reproducible runs.
    seed: int | None = None


class SimDevice(Device):
    """Base class of devices that exist only in software."""

    maturity: ClassVar[Maturity] = Maturity.SIMULATED
    Options: ClassVar[type[BaseModel]] = SimOptions

    clock: SimClock
    rng: random.Random

    def setup(self) -> None:
        options: Any = self.options
        self.clock = SimClock(getattr(options, "time_scale", 1.0))
        self.rng = random.Random(getattr(options, "seed", None))
        for klass in reversed(type(self).__mro__):
            init = vars(klass).get("sim_init")
            if init is not None:
                init(self)

    async def stop(self) -> None:
        for klass in type(self).__mro__:
            sim_stop = vars(klass).get("sim_stop")
            if sim_stop is not None:
                await sim_stop(self)

    async def on_connect(self) -> None:
        for klass in reversed(type(self).__mro__):
            sim_connect = vars(klass).get("sim_connect")
            if sim_connect is not None:
                await sim_connect(self)

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        """Ask every mixin whether ``command`` may run now (its ``sim_precheck``).

        A stop command is not put to them: an interlock that refuses
        everything while a lid is open must not refuse to stop.
        """
        bound = self._commands.get(command) or self._disabled.get(command)
        if bound is not None and bound.spec.stop:
            return
        for klass in type(self).__mro__:
            sim_precheck = vars(klass).get("sim_precheck")
            if sim_precheck is not None:
                await sim_precheck(self, command, params)

    def noise(self, sigma: float) -> float:
        """Gaussian measurement noise with standard deviation ``sigma``."""
        return self.rng.gauss(0.0, sigma) if sigma > 0 else 0.0
