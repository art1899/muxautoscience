"""Pressure and vacuum: measuring them, and holding a setpoint."""

from __future__ import annotations

from typing import Annotated, Literal

from labmux.capability import Capability, Q, command, prop
from labmux.model import Escalation, Risk

__all__ = ["PressureControl", "PressureSensing"]


class PressureSensing(Capability):
    """Measure a pressure or a vacuum.

    For anything with a pressure sensor: vacuum gauges, manometers, the
    transducer of a pump controller, a regulator or a reactor.  A device
    reads either absolute pressure (0 is a perfect vacuum; ambient air is
    about 1013 mbar) or gauge pressure (0 is ambient; a vacuum is negative).
    ``pressure_reference`` says which: check it before comparing a reading
    with a number from anywhere else.

    Driver authors: convert whatever unit the instrument uses to mbar, and
    report a sensor outside its measuring range as a ``DeviceError``, never as
    a clipped number.
    """

    capability_id = "pressure_sensing"

    @prop
    async def pressure_mbar(self) -> float:
        """The pressure measured right now; absolute or gauge, as pressure_reference says."""

    @prop
    async def pressure_reference(self) -> Literal["absolute", "gauge"]:
        """Zero point of this device's readings and setpoints: 'absolute' (a perfect vacuum) or 'gauge' (ambient pressure, so a vacuum is negative)."""


class PressureControl(PressureSensing):
    """Hold a vessel, manifold or line at a pressure or a vacuum.

    For vacuum pumps with a controller and for pressure regulators.  There is
    one setpoint.  It stays active until it is changed, or until
    ``stop_pressure_control`` or ``vent`` ends control.  ``set_pressure``
    returns when the instrument has accepted the setpoint, not when the
    pressure has arrived: to wait for it, watch ``pressure_mbar``.

    Ending control and releasing the pressure are two different things.
    ``stop_pressure_control`` stops the pump or closes the regulator and
    leaves the volume as it is, still evacuated or still pressurised;
    ``vent`` brings it back to ambient.  Not every instrument has a vent
    valve that it can open itself: where ``vent`` is missing, the volume is
    released by hand.

    Every setpoint names its reference, and that must be the device's own
    ``pressure_reference``: 200 mbar absolute is a vacuum, 200 mbar gauge an
    overpressure, so a setpoint in the other reference is refused rather than
    converted.

    Driver authors: narrow ``pressure_mbar`` to what the instrument can reach
    (``limits``) and pin ``reference`` to the one it uses with ``allowed``;
    drop ``ramp_rate_mbar_s`` if it cannot ramp (``unsupported_params``);
    refuse - in ``precheck`` - a new setpoint while the volume is being
    vented; implement ``vent`` only if the instrument has a vent valve under
    its own control.  ``stop()`` should stop the pump or close the regulator,
    and should not vent.  A vent that is under way is not interrupted by
    ``stop()`` or ``stop_pressure_control``: venting is the safe direction, a
    half-vented volume is not.  The limits are the setpoints the instrument
    accepts; an accepted setpoint can still be out of reach of the pump or the
    supply, and ``pressure_mbar`` tells.
    """

    capability_id = "pressure_control"

    @command(
        risk=Risk.MODERATE,
        idempotent=True,
        allowed_while_busy=True,
        escalations=[
            Escalation("pressure_mbar", Risk.HIGH, above=3000, reason="stored-energy hazard (above 3 bar)"),
        ],
        checks=("The vessel and all tubing are rated for this pressure or vacuum",),
    )
    async def set_pressure(
        self,
        pressure_mbar: Annotated[
            float,
            Q(ge=-1100, le=1_000_000, description="Target pressure; absolute or gauge, as reference says."),
        ],
        reference: Annotated[
            Literal["absolute", "gauge"],
            Q(
                description="Zero point of pressure_mbar: 'absolute' (a perfect vacuum) or 'gauge' (ambient pressure, so a vacuum is negative). Must equal the device's pressure_reference."
            ),
        ],
        ramp_rate_mbar_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=100_000,
                description="Approach the target at this rate. Omit to go as fast as the instrument can.",
            ),
        ] = None,
    ) -> None:
        """Set the target pressure and start regulating towards it, pumping down or pressurising as needed.

        Returns once the instrument has accepted the setpoint; reaching it takes
        time. Read pressure_mbar to follow the approach. Refused when reference is
        not the device's pressure_reference - the value is never converted for
        you - and while the volume is being vented.
        """

    @command(risk=Risk.LOW, long_running=True, cancellable=False, optional=True)
    async def vent(self) -> None:
        """End pressure control and open the vent, so that the volume returns to ambient pressure.

        Returns when ambient pressure is reached; once started it cannot be
        cancelled, and stopping the device does not interrupt it either. A
        pressurised volume blows its contents off through the vent;
        an evacuated one draws air or vent gas in.
        """

    @command(risk=Risk.LOW, stop=True)
    async def stop_pressure_control(self) -> None:
        """Stop the pump or close the regulator. Nothing is vented: the volume keeps its pressure or vacuum until it leaks away or vent is called."""

    @prop
    async def target_pressure_mbar(self) -> float | None:
        """The active setpoint, or null while pressure control is off."""
