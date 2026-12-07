"""Chamber atmosphere: gas composition and humidity."""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import AtLeastOneOf, Escalation, Risk

__all__ = ["AtmosphereControl"]


class AtmosphereControl(Capability):
    """Hold the gas composition and the humidity of an incubator chamber or another enclosure.

    There is a setpoint each for CO2, oxygen and relative humidity; an
    instrument offers the ones it can regulate.  A setpoint stays active until
    it is changed, or until ``stop_atmosphere_control`` switches all of them
    off.  ``set_atmosphere`` returns when the instrument has accepted the
    setpoints, not when the chamber has arrived: to wait for it, watch
    ``co2_pct``, ``o2_pct`` and ``humidity_pct``.  The temperature of the
    chamber is ``temperature_control``.

    Driver authors: drop the parameters of ``set_atmosphere`` that the
    instrument does not regulate (``unsupported_params``) and leave their
    properties out; narrow the others to what it can reach (``limits``).
    Raise the risk of ``set_atmosphere`` on equipment where a wrong setpoint
    destroys what is kept in it (incubators with cultures), and add an
    escalation (``escalations``) for ``o2_pct`` where the instrument can
    enrich oxygen above air (fire hazard).  ``stop()`` should close the gas
    inlets, except on equipment whose safe state is to keep regulating
    (again, incubators with cultures).
    """

    capability_id = "atmosphere_control"

    @command(
        risk=Risk.LOW,
        idempotent=True,
        allowed_while_busy=True,
        constraints=[AtLeastOneOf("co2_pct", "o2_pct", "humidity_pct")],
        escalations=[
            Escalation("co2_pct", Risk.MODERATE, above=20, reason="unusually high CO2 (above 20 %)"),
        ],
    )
    async def set_atmosphere(
        self,
        co2_pct: Annotated[
            float | None,
            Q(
                ge=0,
                le=100,
                description="CO2 concentration to hold, in percent by volume. Omit to leave it unchanged.",
            ),
        ] = None,
        o2_pct: Annotated[
            float | None,
            Q(
                ge=0,
                le=100,
                description="Oxygen concentration to hold, in percent by volume; air has about 21. Omit to leave it unchanged.",
            ),
        ] = None,
        humidity_pct: Annotated[
            float | None,
            Q(ge=0, le=100, description="Relative humidity to hold. Omit to leave it unchanged."),
        ] = None,
    ) -> None:
        """Set what the chamber atmosphere should be; the instrument then lets gas in and humidifies to get there.

        Only the setpoints given change; the others stay as they are. Returns once
        the instrument has accepted them; reaching them takes minutes or longer.
        Read co2_pct, o2_pct and humidity_pct to follow the approach.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_atmosphere_control(self) -> None:
        """Close the gas inlets and stop humidifying. The chamber atmosphere then drifts towards room air."""

    @prop(optional=True)
    async def co2_pct(self) -> float:
        """The CO2 concentration measured in the chamber right now, in percent by volume."""

    @prop(optional=True)
    async def o2_pct(self) -> float:
        """The oxygen concentration measured in the chamber right now, in percent by volume."""

    @prop(optional=True)
    async def humidity_pct(self) -> float:
        """The relative humidity measured in the chamber right now."""

    @prop(optional=True)
    async def target_co2_pct(self) -> float | None:
        """The active CO2 setpoint, or null while CO2 is not regulated."""

    @prop(optional=True)
    async def target_o2_pct(self) -> float | None:
        """The active oxygen setpoint, or null while oxygen is not regulated."""

    @prop(optional=True)
    async def target_humidity_pct(self) -> float | None:
        """The active humidity setpoint, or null while humidity is not regulated."""
