"""The simulated implementation of ``acme_uv_exposure``.

A *simulator* in labmux's sense is a mixin class that implements one
capability in software, on top of :class:`labmux.sim.SimDevice`.  Registered
under the ``labmux.simulators`` entry-point group with the capability's id as
its name, it is what ``simulate: true`` builds a *generic twin* from for any
driver of this capability that has no protocol emulator of its own - a
driver somebody else writes for another UV chamber, for example.  (The
driver in this package has an emulator, so its dry runs exercise the
driver's own code instead; see :mod:`acme_labmux.driver`.)

The conventions of :mod:`labmux.sim.base` apply: every piece of state lives
in an attribute named ``sim_uv_...``, created in ``sim_init``; ``sim_stop``
is this mixin's part of the device's safe state; ``sim_precheck`` is its
interlock.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.errors import CommandStoppedError, InterlockError
from labmux.jobs import run_for

from acme_labmux.capability import AcmeUvExposure, UvExposureResult

if TYPE_CHECKING:
    from labmux.sim.base import SimClock

__all__ = ["SimAcmeUvExposure"]


class SimAcmeUvExposure(AcmeUvExposure):
    """Simulated UV chamber: a lamp that is on or off, and a door.

    Simulation state:
        sim_uv_lamp_on: whether the lamp is on.
        sim_uv_door_closed: whether the door is closed (set it to False in a test to open it).
        sim_uv_run: incremented by every start and by every stop that switches the lamp off.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock

    def sim_init(self) -> None:
        self.sim_uv_lamp_on = False
        self.sim_uv_door_closed = True
        self.sim_uv_run = 0

    async def sim_stop(self) -> None:
        self._sim_uv_off()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "expose_uv" and not self.sim_uv_door_closed:
            raise InterlockError(
                "the chamber door is open; the UV lamp cannot be switched on",
                hint="Ask a person to close the chamber door, then send the request again.",
            )

    def _sim_uv_off(self) -> None:
        if self.sim_uv_lamp_on:
            self.sim_uv_lamp_on = False
            self.sim_uv_run += 1

    async def expose_uv(self, intensity_pct: float, duration_s: float) -> UvExposureResult:
        self.sim_uv_run += 1
        run = self.sim_uv_run
        self.sim_uv_lamp_on = True
        started = self.clock.now()

        async def sleep(seconds: float) -> None:
            await self.clock.sleep(seconds)
            if self.sim_uv_run != run:  # switched off from elsewhere: never report success
                raise CommandStoppedError(
                    f"the UV exposure was stopped after {self.clock.now() - started:.0f} s of {duration_s:g} s",
                    hint="Read uv_lamp_on to confirm the lamp is off before you start another exposure.",
                )

        async def off() -> None:
            if self.sim_uv_run == run:  # do not switch off a newer exposure
                self._sim_uv_off()

        await run_for(duration_s, then=off, sleep=sleep, what="UV exposure")
        return {"exposed_s": float(duration_s), "intensity_pct": float(intensity_pct)}

    async def stop_uv_exposure(self) -> None:
        self._sim_uv_off()

    async def uv_lamp_on(self) -> bool:
        return self.sim_uv_lamp_on

    async def door_closed(self) -> bool:
        return self.sim_uv_door_closed
