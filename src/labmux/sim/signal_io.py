"""Simulated DAQ / relay board with analog and digital lines.

Outputs hold what was last written; a digital pulse is stored as "this line
goes back to that state at that time" and resolved from the simulated clock
whenever the board is used, so no timer task is needed and a pulse ends on
time even if nobody is watching.  A self-test cable loops two outputs back to
two inputs, which makes the outputs observable from the inputs, as on a bench
test fixture.

Helpers are named ``_sim_io_...``: mixins end up in one class with the mixins
of other capabilities, where a shorter name (``_check``) would silently
replace, or be replaced by, another mixin's helper of the same name.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal, TypeGuard

from labmux.capabilities.signal_io import AnalogReading, DigitalReading, IoChannel, SignalIo
from labmux.errors import ConfigurationError, InvalidParametersError
from labmux.sim.base import SimClock
from labmux.sim.limits import driver_limit

__all__ = ["SimSignalIo"]

_LOOPBACK_LABEL = "self-test cable to {other}; nothing else is connected"

_DEFAULT_CHANNELS: list[IoChannel] = [
    {
        "channel": "ai0",
        "signal": "analog",
        "direction": "input",
        "label": _LOOPBACK_LABEL.format(other="ao0"),
    },
    {"channel": "ai1", "signal": "analog", "direction": "input", "label": None},
    {
        "channel": "ao0",
        "signal": "analog",
        "direction": "output",
        "label": _LOOPBACK_LABEL.format(other="ai0"),
    },
    {
        "channel": "di0",
        "signal": "digital",
        "direction": "input",
        "label": _LOOPBACK_LABEL.format(other="do0"),
    },
    {"channel": "di1", "signal": "digital", "direction": "input", "label": None},
    {
        "channel": "do0",
        "signal": "digital",
        "direction": "output",
        "label": _LOOPBACK_LABEL.format(other="di0"),
    },
    {"channel": "do1", "signal": "digital", "direction": "output", "label": None},
]

_DEFAULT_LOOPBACK = {"ai0": "ao0", "di0": "do0"}

#: The kind and direction of line each command acts on.
_COMMAND_LINES: dict[str, tuple[Literal["analog", "digital"], Literal["input", "output"]]] = {
    "read_analog_input": ("analog", "input"),
    "write_analog_output": ("analog", "output"),
    "read_digital_input": ("digital", "input"),
    "write_digital_output": ("digital", "output"),
}


def _line(spec: Any) -> IoChannel:
    """One configured line as an IoChannel dict of its own."""
    try:
        name, signal, direction = spec["channel"], spec["signal"], spec["direction"]
        label = spec.get("label")
    except (KeyError, TypeError, AttributeError):
        name = signal = direction = label = None
    if (
        not isinstance(name, str)
        or signal not in ("analog", "digital")
        or direction not in ("input", "output")
    ):
        raise ConfigurationError(
            f"io_channels: {spec!r} does not describe a line",
            hint="Each entry needs 'channel' (the name of the line), 'signal' ('analog' or 'digital') "
            "and 'direction' ('input' or 'output'), and may have a 'label'.",
        )
    return IoChannel(
        channel=name, signal=signal, direction=direction, label=None if label is None else str(label)
    )


def _is_number(value: object) -> TypeGuard[float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _first_number(*candidates: object) -> float:
    """The first of ``candidates`` that is a number; the last one is the default and must be one."""
    for candidate in candidates:
        if _is_number(candidate):
            return float(candidate)
    raise TypeError("no number among the candidates")


def _voltage_range(value: Any, option: str) -> tuple[float, float]:
    """A configured ``[lowest, highest]`` range in volts."""
    problem = ConfigurationError(
        f"{option} must be [lowest, highest] in volts, not {value!r}",
        hint=f"Give the range as two numbers, for example {option}: [-10, 10].",
    )
    try:
        low, high = (float(v) for v in value)
    except (TypeError, ValueError) as exc:
        raise problem from exc
    if not low <= high:
        raise problem
    return low, high


class SimSignalIo(SignalIo):
    """Simulated 16-bit DAQ with +/-10 V analog lines and relay outputs, wired to a self-test cable.

    By default it has two analog inputs (``ai0``, ``ai1``), one analog output
    (``ao0``), two digital inputs (``di0``, ``di1``) and two digital outputs
    (``do0``, ``do1``).  A self-test cable connects ``ao0`` to ``ai0`` and
    ``do0`` to ``di0``; ``do1`` has no label, so it stands for unknown
    equipment.  Inputs without a loopback read what is injected in
    ``sim_analog_inputs`` / ``sim_digital_inputs`` (0 V and off by default).
    Analog readings carry 0.5 mV of noise, about the resolution of a 16-bit
    converter on a +/-10 V range, and a voltage beyond the input range reads
    as the end of the range, as a saturated converter does.  A line of the
    wrong kind or direction and an analog write outside the output range are
    refused (``sim_precheck`` and the commands themselves).

    A pulse (``write_digital_output`` with ``pulse_s``) returns at once; when
    the time is up the line switches to the opposite of the pulsed state,
    unless it was written again first.  A later write, pulsed or not, replaces
    a pulse that is still under way, so two overlapping "on" pulses end with
    the line off when the second one is over.
    ``set_outputs_safe`` (and ``stop()``) puts every output in its safe state
    at once (``safe_outputs``, default off and 0 V) and forgets pending pulses.

    Simulation state:

    * ``sim_analog_outputs`` - ``{channel: volts}`` of every analog output.
    * ``sim_digital_outputs`` - ``{channel: on}`` of every digital output, as of the
      last command (a pulse that ended since is still in ``sim_pulses``).
    * ``sim_pulses`` - ``{channel: (end time, state the line ends in)}`` of pending pulses.
    * ``sim_analog_inputs`` / ``sim_digital_inputs`` - injected levels of inputs that
      are not looped back.

    Options: ``io_channels`` (the list above, as IoChannel dicts; without the
    option, the channels that the device's ``limits`` allow for each of the
    four commands, without labels - so that a generic twin has its driver's
    lines), ``loopback`` (``{input: output}``, both of one kind),
    ``safe_outputs`` (``{output: value}``, true / false for a digital and volts
    for an analog output; unlisted outputs are off / 0 V),
    ``analog_output_range_v`` (``[-10, 10]``; without the option, what the
    device's ``limits`` allow for ``voltage_v``) and ``analog_input_range_v``
    (``[-10, 10]``).  Options that do not describe a board - a line without a
    direction, a safe state for a line that is not an output - are a
    ``ConfigurationError`` when the device is created.
    """

    # Provided by SimDevice.
    clock: SimClock
    options: Any
    noise: Callable[[float], float]

    def sim_init(self) -> None:
        self.sim_analog_outputs: dict[str, float] = {}
        self.sim_digital_outputs: dict[str, bool] = {}
        self.sim_pulses: dict[str, tuple[float, bool]] = {}
        self.sim_analog_inputs: dict[str, float] = {}
        self.sim_digital_inputs: dict[str, bool] = {}
        # Reading every option once here refuses a board that cannot be described when the
        # device is created, not when a line is first used - or when it has to be stopped.
        self._sim_io_go_safe()
        self._sim_io_loops()
        self._sim_io_input_range()

    async def sim_stop(self) -> None:
        self._sim_io_go_safe()

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        kind = _COMMAND_LINES.get(command)
        if kind is None:
            return
        channel = params.get("channel")
        if channel is not None:
            self._sim_io_check_line(str(channel), *kind)
        voltage = params.get("voltage_v")
        if command == "write_analog_output" and _is_number(voltage):
            self._sim_io_check_voltage(float(voltage))

    def _sim_io_lines(self) -> list[IoChannel]:
        """Every line of the board, each as a dict of its own."""
        configured: Any = getattr(self.options, "io_channels", None)
        if configured is not None:
            if not isinstance(configured, list | tuple):
                raise ConfigurationError(
                    f"io_channels must be a list of lines, not {configured!r}",
                    hint="Give one entry per line: {'channel': ..., 'signal': ..., 'direction': ...}.",
                )
            return [_line(line) for line in configured]
        pinned: dict[str, list[Any]] = {}
        for command in _COMMAND_LINES:
            names = driver_limit(self, command, "channel").get("allowed")
            if isinstance(names, list):
                pinned[command] = names
        if not pinned:
            return [line.copy() for line in _DEFAULT_CHANNELS]
        return [
            IoChannel(channel=str(name), signal=signal, direction=direction, label=None)
            for command, (signal, direction) in _COMMAND_LINES.items()
            for name in pinned.get(command, [])
        ]

    def _sim_io_mapping(self, option: str) -> dict[Any, Any]:
        """An option that maps channel names to something; empty if it is not given."""
        configured = getattr(self.options, option, None)
        if configured is None:
            return {}
        if not isinstance(configured, Mapping):
            raise ConfigurationError(
                f"{option} must map channel names to values, not be {configured!r}",
                hint=f"Give it as a mapping, for example {option}: {{<channel>: <value>}}.",
            )
        return dict(configured)

    def _sim_io_safe_states(self) -> tuple[dict[str, float], dict[str, bool]]:
        """The safe state of every analog output and of every digital output."""
        safe = self._sim_io_mapping("safe_outputs")
        low, high = self._sim_io_output_range()
        analog: dict[str, float] = {}
        digital: dict[str, bool] = {}
        for line in self._sim_io_lines():
            if line["direction"] != "output":
                continue
            name = line["channel"]
            value = safe.get(name)
            if line["signal"] == "digital" and (value is None or isinstance(value, bool)):
                digital[name] = bool(value)
            elif line["signal"] == "analog" and value is None:
                analog[name] = 0.0
            elif line["signal"] == "analog" and _is_number(value) and low <= value <= high:
                analog[name] = float(value)
            else:
                raise ConfigurationError(
                    f"safe_outputs: {value!r} is not a state the {line['signal']} output {name!r} can take",
                    hint="Give true or false for a digital output, and a voltage within the output "
                    "range for an analog one.",
                )
        unknown = sorted(str(name) for name in safe if name not in analog and name not in digital)
        if unknown:
            raise ConfigurationError(
                f"safe_outputs names {', '.join(unknown)}, which this device does not have as an output",
                hint=f"Its outputs are: {', '.join([*analog, *digital]) or 'none'}.",
            )
        return analog, digital

    def _sim_io_go_safe(self) -> None:
        """Every output to its safe state, and no pulse pending."""
        analog, digital = self._sim_io_safe_states()
        self.sim_pulses.clear()
        self.sim_analog_outputs.clear()
        self.sim_analog_outputs.update(analog)
        self.sim_digital_outputs.clear()
        self.sim_digital_outputs.update(digital)

    def _sim_io_check_line(self, channel: str, signal: str, direction: str) -> None:
        """Refuse a channel that is not a line of this kind and direction; changes nothing."""
        matching = [
            line["channel"]
            for line in self._sim_io_lines()
            if line["signal"] == signal and line["direction"] == direction
        ]
        if channel not in matching:
            raise InvalidParametersError(
                f"{channel!r} is not a {signal} {direction} of this device",
                hint=f"Use one of the {signal} {direction}s listed in io_channels: "
                f"{', '.join(matching) or 'there are none'}.",
            )

    def _sim_io_output_range(self) -> tuple[float, float]:
        configured = getattr(self.options, "analog_output_range_v", None)
        if configured is not None:
            return _voltage_range(configured, "analog_output_range_v")
        limit = driver_limit(self, "write_analog_output", "voltage_v")
        return _first_number(limit.get("min"), -10.0), _first_number(limit.get("max"), 10.0)

    def _sim_io_input_range(self) -> tuple[float, float]:
        configured = getattr(self.options, "analog_input_range_v", None)
        return (-10.0, 10.0) if configured is None else _voltage_range(configured, "analog_input_range_v")

    def _sim_io_check_voltage(self, voltage_v: float) -> None:
        """Refuse a voltage the converter cannot produce; changes nothing."""
        low, high = self._sim_io_output_range()
        if not low <= voltage_v <= high:
            raise InvalidParametersError(
                f"{voltage_v:g} V is outside the analog output range ({low:g} to {high:g} V)",
                hint=f"Choose a voltage between {low:g} and {high:g} V.",
            )

    def _sim_io_settle(self) -> None:
        """End every pulse whose time is up: those lines are now in the opposite of the pulsed state."""
        now = self.clock.now()
        for channel, (until, ends_in) in list(self.sim_pulses.items()):
            if now >= until:
                self.sim_digital_outputs[channel] = ends_in
                del self.sim_pulses[channel]

    def _sim_io_loops(self) -> dict[tuple[str, str], str]:
        """``{(input, kind): output}`` for every input that a cable connects to an output of its kind."""
        lines = {(line["channel"], line["signal"], line["direction"]) for line in self._sim_io_lines()}
        given = getattr(self.options, "loopback", None) is not None
        wired: dict[tuple[str, str], str] = {}
        for reader, source in (self._sim_io_mapping("loopback") if given else _DEFAULT_LOOPBACK).items():
            kinds = [
                signal
                for signal in ("analog", "digital")
                if isinstance(source, str)
                and (reader, signal, "input") in lines
                and (source, signal, "output") in lines
            ]
            for signal in kinds:
                wired[reader, signal] = source
            # The cable of the default board is simply absent from a board without those lines.
            if given and not kinds:
                raise ConfigurationError(
                    f"loopback: {reader!r}: {source!r} does not connect an input to an output of its kind",
                    hint="Give loopback as {input: output}, both listed in io_channels and both analog "
                    "or both digital.",
                )
        return wired

    async def read_analog_input(self, channel: str) -> AnalogReading:
        self._sim_io_check_line(channel, "analog", "input")
        source = self._sim_io_loops().get((channel, "analog"))
        if source is not None:
            level = self.sim_analog_outputs.get(source, 0.0)
        else:
            level = float(self.sim_analog_inputs.get(channel, 0.0))
        low, high = self._sim_io_input_range()
        return {"voltage_v": min(max(level + self.noise(0.0005), low), high)}

    async def write_analog_output(self, channel: str, voltage_v: float) -> None:
        self._sim_io_check_line(channel, "analog", "output")
        self._sim_io_check_voltage(voltage_v)
        self.sim_analog_outputs[channel] = float(voltage_v)

    async def read_digital_input(self, channel: str) -> DigitalReading:
        self._sim_io_check_line(channel, "digital", "input")
        self._sim_io_settle()
        source = self._sim_io_loops().get((channel, "digital"))
        if source is not None:
            return {"is_on": self.sim_digital_outputs.get(source, False)}
        return {"is_on": bool(self.sim_digital_inputs.get(channel, False))}

    async def write_digital_output(self, channel: str, is_on: bool, pulse_s: float | None = None) -> None:
        self._sim_io_check_line(channel, "digital", "output")
        self._sim_io_settle()
        self.sim_pulses.pop(channel, None)  # written again: a pulse under way no longer ends by itself
        self.sim_digital_outputs[channel] = bool(is_on)
        if pulse_s is not None:
            self.sim_pulses[channel] = (self.clock.now() + pulse_s, not is_on)

    async def set_outputs_safe(self) -> None:
        self._sim_io_go_safe()

    async def io_channels(self) -> list[IoChannel]:
        return self._sim_io_lines()
