"""Simulated balance: a pan whose reading settles after the load changes.

When the load on the pan changes, the displayed value does not jump to it: the
weighing cell swings in and is damped, which the simulation models as a
first-order approach, reading(t) = load + (start - load) * exp(-(t - t0) / tau),
computed in closed form from the simulated clock whenever the balance is read.
The reading counts as settled once it is within two digits (two times the
readability) of the load, as a balance's stability detector decides.

Tests and composed instruments put things on the pan by setting
``sim_pan_load_g``.  The swing starts at that moment, from wherever the
reading was - not when somebody next looks at the display: how long ago the
load changed must not depend on who has read the balance since.
``sim_balance_draft`` simulates an air draft or a vibrating bench: the reading never
settles.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.weighing import Weighing, WeightReading
from labmux.errors import CommandTimeoutError, ConfigurationError, DeviceError, InterlockError

if TYPE_CHECKING:
    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimWeighing"]

#: Load beyond which the balance shows underload: the pan is lifted or removed.
_UNDERLOAD_FRACTION = 0.02
#: A balance re-zeros only within this fraction of its capacity around its factory zero.
_ZERO_RANGE_FRACTION = 0.02


class SimWeighing(Weighing):
    """Simulated analytical balance (220 g x 0.1 mg by default).

    The reading follows a load change as a damped first-order swing with time
    constant ``settle_tau_s`` and is settled within about ten time constants of
    a change of grams.  Every value is rounded to the readability, with noise of
    a third of a digit once settled (the last digit flickers, as on a real
    analytical balance) and more while the pan still swings.  ``read_weight``
    polls the stability detector as a balance does and returns the first
    settled value; ``tare`` and ``zero`` also wait for stability before they
    take the reference - like most balances, which hold a tare key press until
    the reading settles - and fail with a device error if it does not settle
    within ``tare_timeout_s``.  ``zero`` is refused while more than 2 % of the
    capacity is on the pan (the zero range of a typical balance) and clears the
    tare, as a balance's zero key does.  A load above capacity reads as
    overload and a lifted pan as underload: both are device errors, never
    clipped numbers.  A balance has nothing to stop; ``stop()`` leaves it as
    it is.

    Simulation state:
        sim_pan_load_g: true mass on the pan (g); set it to put something on or take it off -
            the swing towards the new load starts when it is set.
        sim_balance_zero_g: load that reads as zero (g), set by ``zero``.
        sim_balance_tare_g: tare subtracted from the gross reading (g).
        sim_balance_draft: set True to keep the reading from ever settling (air draft, vibration).
        sim_balance_seen_load_g: the load the current swing heads for (g); what ``sim_pan_load_g`` reads.
        sim_balance_swing_from_g: gross load the reading started the current swing from (g).
        sim_balance_swing_at: simulated time the current swing started (s).

    Options:
        capacity_g (220.0): largest load the balance weighs.
        readability_g (0.0001): the smallest step of the display.
        settle_tau_s (0.4): time constant of the damped swing after a load change.
        tare_timeout_s (10.0): how long tare and zero wait for a settled reading.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel

        def noise(self, sigma: float) -> float: ...

    def sim_init(self) -> None:
        for name, value in (
            ("capacity_g", self._sim_balance_capacity()),
            ("readability_g", self._sim_balance_readability()),
        ):
            if not value > 0:  # also catches NaN
                raise ConfigurationError(
                    f"{name} must be positive, not {value!r}",
                    hint=f"Give the balance's {name.replace('_g', '')} in grams, for example "
                    f"{'220' if name == 'capacity_g' else '0.0001'}.",
                )
        self.sim_balance_seen_load_g = 0.0
        self.sim_balance_swing_from_g = 0.0
        self.sim_balance_swing_at = self.clock.now()
        self.sim_balance_zero_g = 0.0
        self.sim_balance_tare_g = 0.0
        self.sim_balance_draft = False

    @property
    def sim_pan_load_g(self) -> float:
        """True mass on the pan (g).  Setting it starts the swing of the reading towards the new load."""
        return self.sim_balance_seen_load_g

    @sim_pan_load_g.setter
    def sim_pan_load_g(self, load_g: float) -> None:
        if float(load_g) == self.sim_balance_seen_load_g:
            return
        now = self.clock.now()
        self.sim_balance_swing_from_g = self._sim_balance_load()
        self.sim_balance_swing_at = now
        self.sim_balance_seen_load_g = float(load_g)

    async def sim_stop(self) -> None:
        """Nothing moves on a balance: the safe state is the current one."""

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "zero":
            self._sim_balance_check_zero()

    # -- the model -----------------------------------------------------------

    def _sim_balance_capacity(self) -> float:
        return float(getattr(self.options, "capacity_g", 220.0))

    def _sim_balance_readability(self) -> float:
        return float(getattr(self.options, "readability_g", 0.0001))

    def _sim_balance_tau(self) -> float:
        return max(float(getattr(self.options, "settle_tau_s", 0.4)), 1e-6)

    def _sim_balance_load(self) -> float:
        """What the weighing cell shows now, noise-free: somewhere on its swing towards the load."""
        target = self.sim_balance_seen_load_g
        elapsed = max(0.0, self.clock.now() - self.sim_balance_swing_at)
        return target + (self.sim_balance_swing_from_g - target) * math.exp(
            -elapsed / self._sim_balance_tau()
        )

    def _sim_balance_time_to_settle(self) -> float:
        """Simulated seconds until the reading is settled; 0 when it is; inf with a draft."""
        gap = abs(self._sim_balance_load() - self.sim_balance_seen_load_g)
        if self.sim_balance_draft:
            return math.inf
        band = 2 * self._sim_balance_readability()
        return 0.0 if gap <= band else self._sim_balance_tau() * math.log(gap / band)

    def _sim_balance_net(self) -> float:
        """The displayed net weight: rounded, noisy, and checked for overload and underload."""
        load = self._sim_balance_load()
        capacity = self._sim_balance_capacity()
        if load > capacity:
            raise DeviceError(
                f"overload: the load exceeds the capacity of {capacity:g} g",
                device_code="OVERLOAD",
                hint="Take the load off the pan at once; weigh it in parts or on a larger balance.",
            )
        if load - self.sim_balance_zero_g < -_UNDERLOAD_FRACTION * capacity:
            raise DeviceError(
                "underload: the reading is far below zero",
                device_code="UNDERLOAD",
                hint="Check that the weighing pan is in place and nothing presses up against it, then zero.",
            )
        readability = self._sim_balance_readability()
        unsettled = abs(load - self.sim_balance_seen_load_g) > 2 * readability or self.sim_balance_draft
        sigma = readability * (5.0 if unsettled else 0.3)
        gross = load - self.sim_balance_zero_g + self.noise(sigma)
        return _round_to(gross - self.sim_balance_tare_g, readability)

    async def _sim_balance_wait_settled(self, timeout_s: float) -> bool:
        """Wait until the reading is settled; ``False`` if ``timeout_s`` passes first."""
        deadline = self.clock.now() + timeout_s
        # A loop: the load may change while we wait, as it does on a real pan.
        while (wait := self._sim_balance_time_to_settle()) > 0:
            left = deadline - self.clock.now()
            if left <= 0:
                return False
            await self.clock.sleep(min(wait + 1e-3, left))
        return True

    def _sim_balance_check_zero(self) -> None:
        load = self.sim_pan_load_g
        allowed = _ZERO_RANGE_FRACTION * self._sim_balance_capacity()
        if abs(load) > allowed:
            raise InterlockError(
                f"the pan is not empty: {load:g} g is outside the zero range of +/- {allowed:g} g",
                hint="Take everything off the pan and zero again; to subtract a container, use tare.",
            )

    async def _sim_balance_settle_for(self, what: str) -> float:
        """Wait for a settled reading before ``what``; return the noise-free gross load."""
        timeout = float(getattr(self.options, "tare_timeout_s", 10.0))
        if not await self._sim_balance_wait_settled(timeout):
            raise DeviceError(
                f"the reading did not settle within {timeout:g} s, so the balance could not {what}",
                device_code="UNSTABLE",
                hint="Shield the balance from drafts and vibration (close the draft shield), then try again.",
            )
        self._sim_balance_net()  # overload and underload refuse a tare as well
        return self._sim_balance_load()

    # -- the capability ----------------------------------------------------

    async def read_weight(self, stable_only: bool = True, timeout_s: float = 15.0) -> WeightReading:
        """Return the first settled reading, or the current one with ``stable_only`` false."""
        if stable_only and not await self._sim_balance_wait_settled(timeout_s):
            raise CommandTimeoutError(
                f"the reading did not settle within {timeout_s:g} s",
                hint="Shield the balance from drafts and vibration, make sure nothing is still being "
                "added to the pan, then read again (or read with stable_only false for a live value).",
            )
        stable = self._sim_balance_time_to_settle() == 0
        return WeightReading(weight_g=self._sim_balance_net(), is_stable=stable)

    async def tare(self) -> None:
        """Wait for a settled reading, then subtract the present load."""
        load = await self._sim_balance_settle_for("tare")
        self.sim_balance_tare_g = _round_to(load - self.sim_balance_zero_g, self._sim_balance_readability())

    async def zero(self) -> None:
        """Wait for a settled reading of an empty pan and make it the zero; clears the tare."""
        self._sim_balance_check_zero()
        load = await self._sim_balance_settle_for("zero")
        self.sim_balance_zero_g = load
        self.sim_balance_tare_g = 0.0

    async def weight_g(self) -> float:
        """The live net weight."""
        return self._sim_balance_net()

    async def weight_stable(self) -> bool:
        """Whether the stability detector reports a settled reading."""
        return self._sim_balance_time_to_settle() == 0

    async def tare_weight_g(self) -> float:
        """The tare in force; 0 when none."""
        return self.sim_balance_tare_g

    async def capacity_g(self) -> float:
        """The largest load the balance weighs."""
        return self._sim_balance_capacity()

    async def readability_g(self) -> float:
        """The smallest step of the display."""
        return self._sim_balance_readability()


def _round_to(value: float, step: float) -> float:
    """``value`` rounded to a multiple of ``step``, without binary fractions left over."""
    decimals = max(0, -math.floor(math.log10(step))) if step > 0 else 6
    return round(round(value / step) * step, decimals) if step > 0 else value
