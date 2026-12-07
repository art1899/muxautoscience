"""Analog and digital signals."""

from __future__ import annotations

from typing import Annotated, Literal, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import Name
from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["AnalogReading", "DigitalReading", "IoChannel", "SignalIo"]


@result_type
class IoChannel(TypedDict):
    """One analog or digital line of the device."""

    channel: Annotated[str, Q(description="Name of the line, as the read and write commands accept it.")]
    signal: Annotated[
        Literal["analog", "digital"],
        Q(description="'analog': the line carries a voltage; 'digital': it is either on or off."),
    ]
    direction: Annotated[
        Literal["input", "output"],
        Q(description="'input': the device reads the line; 'output': the device drives it."),
    ]
    label: NotRequired[
        Annotated[
            str | None,
            Q(description="What is wired to the line, in the lab's own words; null when nobody has said."),
        ]
    ]


@result_type
class AnalogReading(TypedDict):
    """One reading of an analog input."""

    voltage_v: Annotated[float, Q(description="Voltage measured at the input.")]


@result_type
class DigitalReading(TypedDict):
    """One reading of a digital input."""

    is_on: Annotated[bool, Q(description="Whether the input is on: logic high, or contact closed.")]


class SignalIo(Capability):
    """Read and write the analog voltages and digital lines of a DAQ, PLC or relay board.

    ``io_channels`` lists every line with its kind, its direction and - where
    the lab has recorded it - what is wired to it.  Each command acts on one
    line of the matching kind and direction, named as in that list.  An output
    does whatever its wiring makes of it: the command that lights a lamp on
    one channel opens a gas valve on the next.  Read the label before writing,
    and treat an output without one as unknown equipment.  All outputs go back
    to their safe states with ``set_outputs_safe``.

    Driver authors: implement the commands the hardware has (a relay board has
    only ``write_digital_output``).  In each of them narrow ``channel`` to the
    lines of its kind and direction (``allowed``), and narrow ``voltage_v`` to
    the output range (``limits``).  Give every output a safe state in the
    driver's options, normally off and 0 V; ``stop()`` and ``set_outputs_safe``
    drive every output there and abandon pulses that are under way.  An output
    is as dangerous as what is wired to it: raise the risk of the write
    commands per site (``risks``), or per line with ``escalations`` on
    ``channel``.
    """

    capability_id = "signal_io"
    capability_title = "Signal I/O"

    @command(risk=Risk.SAFE, optional=True)
    async def read_analog_input(
        self,
        channel: Annotated[Name, Q(description="Analog input to read, as named in io_channels.")],
    ) -> AnalogReading:
        """Measure the voltage at one analog input, once.

        Refused for a channel that io_channels does not list as an analog input.
        """

    @command(risk=Risk.MODERATE, idempotent=True, optional=True)
    async def write_analog_output(
        self,
        channel: Annotated[Name, Q(description="Analog output to set, as named in io_channels.")],
        voltage_v: Annotated[float, Q(ge=-1000, le=1000, description="Voltage to put on the output.")],
    ) -> None:
        """Set one analog output to a voltage; whatever is wired to it responds at once.

        Check the line's label in io_channels for what that is. The output holds
        the voltage until it is written again or set_outputs_safe is called.
        Refused for a channel that io_channels does not list as an analog output.
        """

    @command(risk=Risk.SAFE, optional=True)
    async def read_digital_input(
        self,
        channel: Annotated[Name, Q(description="Digital input to read, as named in io_channels.")],
    ) -> DigitalReading:
        """Read whether one digital input is on or off, once.

        Refused for a channel that io_channels does not list as a digital input.
        """

    @command(risk=Risk.MODERATE, optional=True)
    async def write_digital_output(
        self,
        channel: Annotated[Name, Q(description="Digital output to switch, as named in io_channels.")],
        is_on: Annotated[
            bool,
            Q(description="True switches the line on (logic high, relay energised); false switches it off."),
        ],
        pulse_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=3600,
                description="Keep the new state for this long, then switch to the opposite state. Omit to leave the line as set.",
            ),
        ] = None,
    ) -> None:
        """Switch one digital output (a relay, a logic line) on or off; whatever is wired to it switches too.

        Check the line's label in io_channels for what that is. The line stays as
        set until it is written again or set_outputs_safe is called. With pulse_s
        the command returns at once, without waiting for the pulse to end; when
        the time is up the line switches by itself to the opposite of the pulsed
        state - a pulse that switches a relay on always ends with the relay off,
        whatever the line was before - unless it has been written again in the
        meantime: a later write, pulsed or not, replaces a pulse that is still
        under way. Refused for a channel that io_channels does not list as a
        digital output.
        """

    @command(risk=Risk.LOW, stop=True)
    async def set_outputs_safe(self) -> None:
        """Drive every output to its configured safe state at once (normally off and 0 V), ending any pulse."""

    @prop
    async def io_channels(self) -> list[IoChannel]:
        """Every line of the device: its name, analog or digital, input or output, and what is wired to it."""
