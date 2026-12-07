"""Temperature: measuring it, and holding a setpoint."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Escalation, Risk

__all__ = ["TemperatureControl", "TemperatureSensing"]


class TemperatureSensing(Capability):
    """Measure a temperature.

    For anything with a temperature probe: thermometers and data loggers, the
    block of a heater, a bath, the chamber of an incubator or a freezer.
    """

    capability_id = "temperature_sensing"

    @prop
    async def temperature_c(self) -> float:
        """The temperature measured right now."""


class TemperatureControl(TemperatureSensing):
    """Hold a block, plate nest, vessel, bath or chamber at a temperature.

    There is one setpoint.  It stays active until it is changed or switched
    off with ``stop_temperature_control``.  ``set_temperature`` returns when
    the instrument has accepted the setpoint, not when the temperature has
    arrived: to wait for it, watch ``temperature_c``.

    Driver authors: narrow ``temperature_c`` to what the instrument can reach
    (``limits``), drop ``ramp_rate_c_min`` if it cannot ramp
    (``unsupported_params``), and raise the risk of ``set_temperature`` on
    equipment where a wrong setpoint destroys what is kept in it (freezers,
    incubators with cultures).  ``stop()`` should switch heating off, except
    on equipment whose safe state is to keep holding (cold storage).
    """

    capability_id = "temperature_control"

    @command(
        risk=Risk.LOW,
        idempotent=True,
        allowed_while_busy=True,
        escalations=[
            Escalation(
                "temperature_c", Risk.MODERATE, above=60, reason="hot enough to burn skin (above 60 degC)"
            ),
            Escalation(
                "temperature_c", Risk.HIGH, above=150, reason="fire and severe burn hazard (above 150 degC)"
            ),
            Escalation(
                "temperature_c",
                Risk.MODERATE,
                below=-20,
                reason="cold enough to injure skin (below -20 degC)",
            ),
        ],
    )
    async def set_temperature(
        self,
        temperature_c: Annotated[float, Q(ge=-273.15, le=3000, description="Target temperature.")],
        ramp_rate_c_min: Annotated[
            float | None,
            Q(
                gt=0,
                le=6000,
                description="Approach the target at this rate. Omit to go as fast as the instrument can.",
            ),
        ] = None,
    ) -> None:
        """Set the target temperature and start regulating towards it.

        Returns once the instrument has accepted the setpoint; reaching it takes
        time. Read temperature_c to follow the approach.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_temperature_control(self) -> None:
        """Switch heating and cooling off. The temperature then drifts towards ambient."""

    @prop
    async def target_temperature_c(self) -> float | None:
        """The active setpoint, or null while temperature control is off."""
