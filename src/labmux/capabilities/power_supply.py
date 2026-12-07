"""Programmable DC power supplies."""

from __future__ import annotations

from typing import Annotated, Literal

from labmux.capability import Capability, Q, command, prop
from labmux.model import Escalation, Risk

__all__ = ["PowerSupply"]

_HAZARDOUS_VOLTAGE = "hazardous voltage (beyond 60 V)"


class PowerSupply(Capability):
    """Feed a load from a programmable DC output: a voltage setpoint with a current limit.

    ``set_output`` chooses the voltage and the current limit,
    ``enable_output`` switches the output on, ``disable_output`` switches it
    off.  Set first, then enable; once the output is on, ``set_output``
    reaches the load at once.  The supply holds the voltage while the load
    draws less than the current limit ("cv", constant voltage); a load that
    would draw more gets the limit, at a lower voltage ("cc", constant
    current).  To drive a set current, give that current as the limit and the
    highest voltage the load may see as the voltage.  A supply with several
    outputs appears as one device per output.

    Driver authors: narrow ``voltage_v`` and ``current_limit_a`` to the
    ratings of the output (``limits``), and to one polarity unless it is
    bipolar.  Refuse - in ``precheck`` - ``enable_output`` until
    ``set_output`` has been called since connecting, so that setpoints left
    in the instrument by an earlier user never reach a load.  ``stop()``
    should switch the output off.
    """

    capability_id = "power_supply"

    @command(
        risk=Risk.MODERATE,
        idempotent=True,
        escalations=[
            Escalation("voltage_v", Risk.HIGH, above=60, reason=_HAZARDOUS_VOLTAGE),
            Escalation("voltage_v", Risk.HIGH, below=-60, reason=_HAZARDOUS_VOLTAGE),
        ],
    )
    async def set_output(
        self,
        voltage_v: Annotated[
            float,
            Q(
                ge=-100_000,
                le=100_000,
                description="Voltage to hold at the output terminals; the sign is the polarity.",
            ),
        ],
        current_limit_a: Annotated[
            float,
            Q(
                ge=0,
                le=10_000,
                description="Most current the output may deliver; a load that would draw more gets a lower voltage instead.",
            ),
        ],
    ) -> None:
        """Set the voltage and the current limit of the output; they reach the load at once if the output is on.

        If the output is off, they are only stored: nothing is energised until
        enable_output.
        """

    @command(
        risk=Risk.MODERATE,
        idempotent=True,
        checks=("The load is connected with the right polarity and rated for the setpoints",),
    )
    async def enable_output(self) -> None:
        """Switch the output on: the terminals, and whatever is wired to them, are energised at the setpoints.

        The output stays on until disable_output. Refused until set_output has
        been called since the device was connected, so that old setpoints left in
        the instrument are never applied unseen.
        """

    @command(risk=Risk.LOW, stop=True)
    async def disable_output(self) -> None:
        """Switch the output off. The setpoints are kept; capacitors in the supply and in the load can stay charged for a while."""

    @prop
    async def output_enabled(self) -> bool:
        """Whether the output is switched on."""

    @prop
    async def output_voltage_v(self) -> float:
        """The voltage measured at the output terminals right now."""

    @prop
    async def output_current_a(self) -> float:
        """The current measured at the output right now."""

    @prop
    async def target_voltage_v(self) -> float:
        """The voltage setpoint, whether the output is on or off."""

    @prop
    async def current_limit_a(self) -> float:
        """The current limit, whether the output is on or off."""

    @prop(optional=True)
    async def output_mode(self) -> Literal["off", "cv", "cc"]:
        """What the output is doing: 'off', 'cv' (holding the voltage setpoint) or 'cc' (holding the current limit, at a lower voltage)."""
