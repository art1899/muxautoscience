"""Gas flow control."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Risk

__all__ = ["GasFlowControl"]


class GasFlowControl(Capability):
    """Regulate the flow of a gas with a mass flow controller.

    There is one setpoint.  Once it is set, gas flows from the supply into
    whatever is connected downstream until the setpoint is changed or
    ``stop_flow`` closes the valve: nothing ends the flow on its own.
    ``set_flow_rate`` returns when the instrument has accepted the setpoint;
    watch ``flow_rate_sccm`` to see that the flow follows, which it does not
    when the supply is shut or empty.

    Flow is in sccm, standard cubic centimetres per minute: the volume the gas
    would take up at standard conditions, so a number means the same amount of
    gas whatever the pressure and temperature in the line (1000 sccm is one
    standard litre per minute).  Which temperature counts as standard - 0, 20
    or 25 degC - is set in the instrument and shifts that amount by up to 9 %.
    A controller meters correctly only the gas it is set up for
    (``gas_type``).

    Driver authors: narrow ``flow_rate_sccm`` to the controller's full scale
    (``limits``) and convert from whatever the instrument speaks (percent of
    full scale, litres per minute).  Raise the risk of ``set_flow_rate`` to
    HIGH (``risks``) for toxic, flammable, oxidising or asphyxiant gases.
    ``stop()`` does what ``stop_flow`` does: it closes the valve and switches
    flow control off.
    """

    capability_id = "gas_flow_control"

    @command(
        risk=Risk.MODERATE,
        idempotent=True,
        allowed_while_busy=True,
        checks=(
            "The downstream path is open and vented safely",
            "The connected gas is the one this controller is set up for",
        ),
    )
    async def set_flow_rate(
        self,
        flow_rate_sccm: Annotated[
            float,
            Q(
                ge=0,
                le=1_000_000,
                description="Flow to hold, in standard cubic centimetres per minute; 0 closes the control valve.",
            ),
        ],
    ) -> None:
        """Set the flow and start regulating: the control valve opens and gas flows downstream.

        Returns once the instrument has accepted the setpoint; the flow settles
        within seconds. Gas keeps flowing until the setpoint is changed or
        stop_flow is called. Read flow_rate_sccm to check that the flow follows.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_flow(self) -> None:
        """Switch flow control off and close the control valve; target_flow_rate_sccm then reads null. A control valve is not a tight shut-off: a trace of gas can still pass."""

    @prop
    async def flow_rate_sccm(self) -> float:
        """The flow measured right now."""

    @prop
    async def target_flow_rate_sccm(self) -> float | None:
        """The active setpoint, or null while flow control is off. A setpoint of 0 is an active setpoint: the controller holds the valve closed and this still reads 0."""

    @prop(optional=True)
    async def gas_type(self) -> str:
        """The gas the controller is set up to meter, as the instrument names it (for example 'N2')."""
