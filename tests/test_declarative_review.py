"""Regression tests for the review of declarative drivers (security F01-F15, usability DD-01-DD-13).

Each test names the finding it covers.  They use the public API of
:mod:`labmux.declarative` and scripted instruments only.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import Approver
from labmux import CallContext, Lab
from labmux.config import build_lab
from labmux.declarative import (
    DeclarativeDevice,
    capability_outline,
    driver_json_schema,
    load_driver,
    load_driver_file,
    main,
    run_checks,
)
from labmux.device import Device
from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
    LabmuxError,
)
from labmux.model import Maturity
from labmux.registry import registry
from labmux.transports.base import StreamTransport
from labmux.transports.emulated import EmulatedTransport, Emulator, LineEmulator, ScriptedEmulator

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]
DEFINITIONS = ROOT / "src" / "labmux" / "drivers" / "definitions"
DOCS = ROOT / "docs" / "declarative-drivers.md"


# ---------------------------------------------------------------- helpers


def define(text: str, **kwargs: Any) -> type[Device]:
    return load_driver(yaml.safe_load(textwrap.dedent(text)), source="<test>", **kwargs)


def problems(text: str) -> str:
    with pytest.raises(ConfigurationError) as info:
        define(text)
    return info.value.message


def device(
    cls: type[Device],
    replies: dict[str, Any] | LineEmulator | None = None,
    *,
    options: dict[str, Any] | None = None,
    timeout_s: float = 0.2,
) -> tuple[DeclarativeDevice, LineEmulator]:
    emulator = replies if isinstance(replies, LineEmulator) else ScriptedEmulator(replies or {})
    # An emulator answers while it is written to, so a short settle time loses nothing: it is how
    # long the driver listens after a send: for an answer (see the tests of replies and requests).
    transport = EmulatedTransport(emulator, timeout_s=timeout_s, resync_settle_s=0.02)
    dev = cls("dev", transport=transport, options=options or {})
    assert isinstance(dev, DeclarativeDevice)

    async def no_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    vars(dev)["_sleep"] = no_sleep
    return dev, emulator


def received(emulator: LineEmulator) -> list[str]:
    assert isinstance(emulator, ScriptedEmulator)
    return emulator.received


HEAD = """
labmux_driver: 1
driver: acme.thermo_bath
description: Refrigerated circulating bath (RS-232).
"""

#: The smallest file that acts: a bath with one acting command and a stop.
BATH = (
    HEAD
    + """
errors:
  replies:
    - match: "ERR {code:d}"
      message: "the bath reported error {code}"
      codes: {3: setpoint refused}
capabilities: [temperature_control]
properties:
  temperature_c: {query: "RT", parse: "{value:f}"}
  target_temperature_c: {query: "RS", parse: "{value:f}"}
commands:
  set_temperature:
    unsupported: [ramp_rate_c_min]
    steps:
      - send: "SS {temperature_c:.2f}"
      - query: "SO 1"
        expect: "OK"
  stop_temperature_control:
    query: "SO 0"
    expect: "OK"
stop:
  - {query: "SO 0", expect: "OK"}
"""
)


def widget(body: str, extra: str = "", stop: str = "stop: [{send: HALT}]") -> str:
    """A file with no capability and one extension command ``run``."""
    return "\n".join(
        [
            "labmux_driver: 1",
            "driver: acme.widget",
            "description: A widget.",
            "capabilities: []",
            textwrap.dedent(extra).strip(),
            "extensions:",
            "  commands:",
            "    run:",
            textwrap.indent(textwrap.dedent(body).strip(), " " * 6),
            stop,
        ]
    )


# ---------------------------------------------------------------- F01: privileges of extensions


def test_f01_safe_extension_needs_a_rule_for_queries() -> None:
    message = problems(widget("description: Ask.\nrisk: safe\nquery: 'STAT'\nexpect: OK"))
    assert "transport.queries_end_with" in message


def test_f01_safe_extension_may_only_ask() -> None:
    rule = "transport: {queries_end_with: '?'}"
    assert "cannot be risk: safe" in problems(widget("description: X.\nrisk: safe\nsend: 'GO'", rule))
    message = problems(widget("description: X.\nrisk: safe\nquery: 'GO'\nexpect: OK", rule))
    assert "'?'" in message
    cls = define(widget("description: Ask.\nrisk: safe\nquery: 'STAT?'\nexpect: OK", rule))
    dev, _ = device(cls)
    assert dev.commands["run"].read_only


def test_f01_reading_may_not_be_a_message_that_acts() -> None:
    text = BATH.replace(
        "stop:",
        "extensions:\n  properties:\n    heater_state:\n      description: Heater.\n      type: string\n"
        '      query: "SO 1"\nstop:',
    )
    assert "which acts on the instrument" in problems(text)


def test_f01_extension_may_not_send_a_capability_message() -> None:
    text = BATH.replace(
        "stop:",
        "extensions:\n  commands:\n    preheat:\n      description: Preheat.\n      risk: low\n"
        '      send: "SS 150.00"\nstop:',
    )
    assert "limits, escalations and risk of set_temperature would not apply" in problems(text)


def test_f01_stop_extension_only_sends_stop_messages() -> None:
    text = BATH.replace(
        "stop:",
        "extensions:\n  commands:\n    park:\n      description: Park.\n      risk: low\n      stop: true\n"
        '      query: "PARK"\n      expect: OK\nstop:',
    )
    assert "is not one of the messages of the stop: section" in problems(text)
    good = BATH.replace(
        "stop:",
        "extensions:\n  commands:\n    halt:\n      description: Halt.\n      risk: low\n      stop: true\n"
        '      query: "SO 0"\n      expect: OK\nstop:',
    )
    assert define(good)


# ---------------------------------------------------------------- F02: shipped drivers after a failure


async def test_f02_scpi_rejected_setpoint_stops_and_keeps_the_interlock() -> None:
    cls = load_driver_file(DEFINITIONS / "scpi_power_supply.yaml")
    queue = ['-222,"Data out of range"', '0,"No error"']
    supply = ScriptedEmulator(
        {
            "*IDN?": "ACME,PS-3005,SN1,1.0",
            "SYST:ERR?": lambda _line: queue.pop(0) if queue else '0,"No error"',
        }
    )
    dev, _ = device(cls, supply)
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_output", {"voltage_v": 40, "current_limit_a": 4})
    assert "-222" in info.value.message and "'OUTP OFF'" in info.value.message
    assert supply.received[-2:] == ["OUTP OFF", "SYST:ERR?"]
    with pytest.raises(InterlockError, match="call set_output first"):
        await dev.precheck("enable_output", {})


async def test_f02_namur_failed_setpoint_stops_and_target_is_not_hidden() -> None:
    cls = load_driver_file(DEFINITIONS / "namur_hotplate_stirrer.yaml")
    plate = ScriptedEmulator({"IN_NAME": "RCT digital", "IN_SP_1": "100.0 1"})
    dev, _ = device(cls, plate)
    await dev.connect()
    # Not known since connecting: the instrument's own setpoint is reported, never hidden.
    assert await dev.read("target_temperature_c") == 100.0
    with pytest.raises(DeviceError, match="read back"):
        await dev.invoke("set_temperature", {"temperature_c": 150})
    assert plate.received[-2:] == ["STOP_1", "STOP_4"]


# ---------------------------------------------------------------- F03: unused parameters


def test_f03_unused_capability_parameter_is_refused() -> None:
    text = BATH.replace('- send: "SS {temperature_c:.2f}"', '- send: "SS 20.00"')
    assert "the parameter 'temperature_c' is never sent" in problems(text)
    text = BATH.replace("    unsupported: [ramp_rate_c_min]\n", "")
    assert "ramp_rate_c_min" in problems(text)


def test_f03_unused_extension_parameter_is_refused() -> None:
    body = "description: X.\nrisk: low\nparams: {count_n: {type: integer, description: N.}}\nsend: GO"
    assert "count_n" in problems(widget(body))


# ---------------------------------------------------------------- F04: matching cannot backtrack


def _match_time(pattern: str, reply: str) -> float:
    """Load a file whose property reads ``pattern``, and time one match against ``reply``."""
    text = HEAD + textwrap.dedent(
        f"""
        transport: {{queries_end_with: "?", max_reply_chars: 65536}}
        capabilities: []
        extensions:
          properties:
            ident:
              description: Text.
              type: string
              query: "ID?"
              parse: '{pattern}'
        """
    )
    program = define(text)._lm()  # type: ignore[attr-defined]
    compiled = program.properties["ident"].parse
    start = time.perf_counter()
    compiled.match(reply)
    return time.perf_counter() - start


@pytest.mark.parametrize(
    ("pattern", "reply"),
    [
        ("{a},{b},{c},{d},{value}", "," * 20000 + "x"),
        ("{a} {b} {c} {value:w} END", "a " * 10000),
        ("{a}:{b}:{value}", ":" * 20000),
        ("/(?P<a>[^,]*),(?P<value>[^X]*)X/", "," * 20000),
        ("/(?P<a>a*)(?P<value>b*)c/", "a" * 30000),
    ],
)
def test_f04_hostile_replies_are_matched_quickly(pattern: str, reply: str) -> None:
    assert _match_time(pattern, reply) < 0.2


@pytest.mark.parametrize(
    ("regex", "reason"),
    [
        ("/a?a?a?a?a?aaaaa/", "could match the same characters"),
        ("/(?P<value>.*),/", "could match the same characters"),
        ("/(a+)+b/", "can take forever"),
        ("/(a|aa)*b/", "can take forever"),
        ("/(?P<value>.*?)x/", ""),
        ("/(?=a)a/", ""),
        ("/(a)\\1/", ""),
    ],
)
def test_f04_backtracking_regexes_are_refused(regex: str, reason: str) -> None:
    message = problems(
        BATH.replace('{query: "RT", parse: "{value:f}"}', f"{{query: \"RT\", parse: '{regex}'}}")
    )
    assert "temperature_c.parse" in message
    assert reason in message


def test_f04_random_patterns_stay_fast() -> None:
    rng = random.Random(4)
    pieces = ["{a}", "{b:w}", "{c:f}", ",", " ", ":", "x", "{}", "{value}"]
    for _ in range(40):
        pattern = "".join(rng.choice(pieces) for _ in range(rng.randint(2, 7)))
        try:
            took = _match_time(pattern, "".join(rng.choice(", :x1.") for _ in range(4000)))
        except ConfigurationError:
            continue
        assert took < 0.2, pattern


async def test_f04_caller_text_is_measured_before_the_pattern() -> None:
    body = (
        "description: X.\nrisk: low\n"
        "params: {label: {type: string, pattern: '[A-Z]*', max_length: 16, description: L.}}\n"
        "send: 'LBL {label}'"
    )
    dev, emulator = device(define(widget(body)))
    await dev.connect()
    start = time.perf_counter()
    with pytest.raises(InvalidParametersError, match="label") as info:
        await dev.invoke("run", {"label": "A" * 100_000})
    assert "too long" in info.value.message
    assert time.perf_counter() - start < 0.2
    assert received(emulator) == []


# ---------------------------------------------------------------- F05: stop fits the lab's stop time


@pytest.mark.parametrize(
    ("stop", "expected"),
    [
        ('[{query: "SO 0", expect: OK, timeout_s: 30}]', "must be at most 2"),
        ('[{send: "SO 0"}, {wait_s: 12}]', "at most 1 s"),
        ('[{send: "SO 0"}, {wait_s: "hold_s"}]', "fixed time"),
        ("[" + ", ".join(['{query: "SO 0", expect: OK}'] * 3) + "]", "more than the 4 s"),
        ('[{send: "SO 0"}, {until: {query: "S?", done: "true", timeout_s: 5}}]', "remove until:"),
    ],
)
def test_f05_stop_sections_that_take_too_long_are_refused(stop: str, expected: str) -> None:
    text = BATH.replace('stop:\n  - {query: "SO 0", expect: "OK"}\n', f"stop: {stop}\n")
    assert expected in problems(text)


# ---------------------------------------------------------------- F06: replies in order


async def test_f06_error_line_answering_a_send_fails_the_command() -> None:
    class Bath(LineEmulator):
        def __init__(self) -> None:
            super().__init__()
            self.lines: list[str] = []

        def handle(self, line: str) -> str | None:
            self.lines.append(line)
            if line.startswith("SS "):
                return "ERR 3"
            return "OK" if line.startswith("SO") else None

    bath = Bath()
    dev, _ = device(define(BATH), bath)
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_temperature", {"temperature_c": 30})
    assert "error 3: setpoint refused" in info.value.message
    assert bath.lines[-1] == "SO 0"


async def test_f06_unasked_line_is_shown_with_what_it_answers() -> None:
    text = BATH.replace(
        'errors:\n  replies:\n    - match: "ERR {code:d}"\n      message: "the bath reported error {code}"\n'
        "      codes: {3: setpoint refused}\n",
        "",
    )
    dev, emulator = device(define(text), {"SS 30.00": "WARN", "SO 1": "OK", "SO 0": "OK"})
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_temperature", {"temperature_c": 30})
    # Read right after the message it answers, and the command goes no further: 'SO 1' is not sent.
    assert "answered 'WARN' to 'SS 30.00'" in info.value.message
    assert "query: with expect:" in (info.value.hint or "")
    assert received(emulator) == ["SS 30.00", "SO 0"]


async def test_f06_late_reply_is_not_taken_for_the_next_answer() -> None:
    class Late(EmulatedTransport):
        """A line that answers while it is listened to, except that its first answer comes late.

        That answer arrives only after the read that waited for it has given up: during the next
        read that waits for something, or else with the next request, just ahead of its answer -
        where it would be taken for that answer.  The line is driven by the transport's own reads
        and writes, not by a clock, so the late answer is late, and every other one in time,
        however slowly the computer runs.
        """

        def __init__(self, emulator: Emulator, **kwargs: Any) -> None:
            super().__init__(emulator, **kwargs)
            self.late = b""  # the first answer, until it arrives
            self.overdue = False  # its read has given up: it arrives with the next use of the line
            self.arrived = False
            self.answers: list[bytes] = []  # the others, sent while the driver listens

        def _late_answer_arrives(self) -> None:
            if self.overdue:
                self.overdue, self.arrived = False, True
                self.inject(self.late)
                self.late = b""

        async def _write(self, data: bytes) -> None:
            self._late_answer_arrives()
            reply = self.emulator.receive(data)
            if reply and not self.late and not self.arrived:
                self.late = reply
            elif reply:
                self.answers.append(reply)

        async def _listened(self, read: Any) -> bytes:
            if self.current_timeout_s:  # a read that waits, not a look at what is there already
                self._late_answer_arrives()
            while self.answers:
                self.inject(self.answers.pop(0))
            try:
                data: bytes = await read
            except asyncio.CancelledError:  # the read gave up (its time limit)
                self.overdue = bool(self.late)
                raise
            return data

        async def _read_until(self, terminator: bytes) -> bytes:
            return await self._listened(super()._read_until(terminator))

        async def _read_exactly(self, count: int) -> bytes:
            return await self._listened(super()._read_exactly(count))

    plate = ScriptedEmulator({"RT": "21.3", "RS": "80.0"})
    cls = define(BATH)
    line = Late(plate, timeout_s=0.05)  # the time limit only of reads that find nothing
    dev = cls("dev", transport=line)
    assert isinstance(dev, DeclarativeDevice)
    await dev.connect()
    with pytest.raises(CommandTimeoutError):
        await dev.read("temperature_c")
    assert line.overdue  # '21.3' is on its way, after its read gave up
    assert await dev.read("target_temperature_c") == 80.0
    assert line.arrived  # it came before the next request was answered, and was not taken for '80.0'
    assert await dev.read("temperature_c") == 21.3


async def test_f06_scpi_not_a_number_is_not_a_reading() -> None:
    cls = load_driver_file(DEFINITIONS / "scpi_power_supply.yaml")
    dev, _ = device(cls, {"*IDN?": "A,B,C,D", "MEAS:VOLT?": "9.91E37"})
    await dev.connect()
    with pytest.raises(DeviceError, match="no usable number"):
        await dev.read("output_voltage_v")


# ---------------------------------------------------------------- F07: maturity and stop claims


def test_f07_a_file_cannot_promote_itself() -> None:
    cls = define(BATH + "maturity: verified\n")
    assert cls.maturity is Maturity.EXPERIMENTAL
    assert cls.claimed_maturity is Maturity.VERIFIED  # type: ignore[attr-defined]
    assert any("accept_maturity" in w for w in cls.definition_warnings)  # type: ignore[attr-defined]
    trusted = define(BATH + "maturity: verified\n", accept_maturity=True)
    assert trusted.maturity is Maturity.VERIFIED


def test_f07_stop_must_send_and_check() -> None:
    assert "no step sends anything for certain" in problems(
        BATH.replace('stop:\n  - {query: "SO 0", expect: "OK"}\n', "stop: [{wait_s: 0}]\n")
    )
    assert "would not notice if the instrument refused" in problems(
        BATH.replace('stop:\n  - {query: "SO 0", expect: "OK"}\n', 'stop: [{query: "SO 0"}]\n')
    )


# ---------------------------------------------------------------- F08: free text into state


def test_f08_free_text_cannot_reach_state() -> None:
    # valve_switching takes the position as free text: it may not be sent, not even through state.
    valve = HEAD + textwrap.dedent(
        """
        capabilities: [valve_switching]
        state: {wanted: "1"}
        properties:
          valve_position: {query: "/1?6R", parse: "{value}"}
          valve_positions: {query: "/1?801R", parse: "{value}"}
        commands:
          set_valve_position:
            steps:
              - set: {wanted: %s}
              - send: "/1o{wanted}R"
        stop:
          - {send: "/1TR"}
        """
    )
    for spelling in ("position", '"(position)"', '"position if true else position"'):
        assert "free text and cannot be kept in state" in problems(valve % spelling), spelling


def test_f08_structured_parameters_are_refused() -> None:
    body = "description: X.\nrisk: low\nparams: {items: {type: object, description: I.}}\nsend: 'GO {items}'"
    assert "is not one of number, integer, boolean, string" in problems(widget(body))


# ---------------------------------------------------------------- F09: closing the lab


def test_f09_docs_say_that_closing_the_lab_does_not_stop() -> None:
    text = DOCS.read_text()
    assert "Closing the lab does not stop instruments" in text
    assert "when the lab shuts down" not in text


# ---------------------------------------------------------------- F10: YAML typing


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (("capabilities:", "x: &a {b: 1}\ncapabilities:"), "anchors and aliases"),
        (("description: Refrigerated", "<<: {maturity: verified}\ndescription: Refrigerated"), "merge keys"),
        (("codes: {3: setpoint refused}", "codes: {3: a, 03: b}"), "mean the same to YAML"),
        (("capabilities:", "maturity: experimental\nmaturity: verified\ncapabilities:"), "appears twice"),
    ],
)
def test_f10_yaml_surprises_are_refused(tmp_path: Path, change: tuple[str, str], expected: str) -> None:
    path = tmp_path / "bath.yaml"
    path.write_text(BATH.replace(*change, 1))
    with pytest.raises(ConfigurationError, match=expected):
        load_driver_file(path)


def test_f10_numbers_yaml_rewrites_are_refused_as_words(tmp_path: Path) -> None:
    text = widget(
        "description: X.\nrisk: low\nparams: {mode: {type: string, enum: [a, b], description: M.}}\n"
        "send: 'MODE {mode}'\nmap: {mode: {a: 010, b: '2'}}"
    )
    path = tmp_path / "w.yaml"
    path.write_text(text)
    with pytest.raises(ConfigurationError) as info:
        load_driver_file(path)
    assert 'write it in quotes, "010"' in info.value.message
    path.write_text(text.replace("a: 010", "a: '010'"))
    assert load_driver_file(path)


# ---------------------------------------------------------------- F11: cancellation while draining


async def test_f11_cancelled_while_draining_the_queue_still_stops() -> None:
    text = (
        HEAD
        + """
capabilities: []
errors:
  after_command: {query: "ERR?", parse: "{code:d}", empty_when: code == 0, message: "error {code}"}
extensions:
  commands:
    go:
      description: Go.
      risk: low
      steps:
        - send: "GO"
        - query: "CHK?"
          expect: "OK"
stop:
  - {send: "OFF"}
"""
    )
    # CHK? fails (wrong reply), then ERR? never answers: cancel during that drain.
    dev, emulator = device(define(text), {"CHK?": "BAD"}, timeout_s=1.0)
    await dev.connect()
    task = asyncio.create_task(dev.invoke("go", {}))
    for _ in range(200):
        await asyncio.sleep(0.005)
        if "ERR?" in received(emulator):
            break
    task.cancel()
    with pytest.raises((asyncio.CancelledError, LabmuxError)):
        await task
    assert "OFF" in received(emulator)


# ---------------------------------------------------------------- F12: until measures clock time


async def test_f12_until_counts_the_time_replies_take() -> None:
    body = (
        "description: Wait.\nrisk: low\nlong_running: true\n"
        "until: {query: 'STAT?', expect: '{:w}', done: 'false', poll_s: 1, timeout_s: 3}"
    )
    clock = [0.0]

    def slow(_line: str) -> str:
        clock[0] += 2.0  # every reply takes two seconds
        return "BUSY"

    dev, emulator = device(define(widget(body)), {"STAT?": slow})
    vars(dev)["_now"] = lambda: clock[0]
    await dev.connect()
    with pytest.raises(CommandTimeoutError) as info:
        await dev.invoke("run", {})
    assert received(emulator).count("STAT?") <= 2
    seconds = float(re.search(r"after ([0-9.]+) s", info.value.message).group(1))  # type: ignore[union-attr]
    assert seconds >= 3


# ---------------------------------------------------------------- F13: no raw exceptions


def test_f13_loader_errors_are_labmux_errors_with_hints(tmp_path: Path) -> None:
    deep = tmp_path / "deep.yaml"
    deep.write_text("a: " + "[" * 3000 + "]" * 3000 + "\n")
    folder = tmp_path / "dir.yaml"
    folder.mkdir()
    big_number = tmp_path / "num.yaml"
    big_number.write_text(
        BATH + "checks:\n  - read: temperature_c\n    exchange: []\n    value: " + "9" * 400
    )
    for path in (deep, folder, tmp_path / "missing.yaml", big_number):
        with pytest.raises(ConfigurationError) as info:
            load_driver_file(path)
        assert info.value.hint, path


async def test_f13_run_checks_and_invoke_raise_labmux_errors() -> None:
    with pytest.raises(ConfigurationError):
        await run_checks(Device)
    body = "description: X.\nrisk: low\nparams: {volume_ml: {type: number, description: V.}}\nsend: 'V {volume_ml:.2f}'"
    dev, _ = device(define(widget(body)))
    await dev.connect()
    for value in (10**400, 1e300):
        with pytest.raises(InvalidParametersError) as info:
            await dev.invoke("run", {"volume_ml": value})
        assert info.value.hint


# ---------------------------------------------------------------- F14: text from the instrument


async def test_f14_text_from_the_instrument_is_printable() -> None:
    text = (
        HEAD
        + """
transport: {queries_end_with: "?"}
identify: {query: "*IDN?", parse: "{vendor},{model}"}
capabilities: []
extensions:
  properties:
    label:
      description: Label.
      type: string
      query: "LBL?"
      parse: "{value}"
"""
    )
    evil = "X\x1b]0;owned\x07\x1b[2J"
    dev, _ = device(define(text), {"*IDN?": f"ACME,{evil}", "LBL?": evil})
    await dev.connect()
    assert all(c.isprintable() for c in dev.identity["model"])
    value = await dev.read("label")
    assert isinstance(value, str) and "\x1b" not in value and "\\x1b" in value


async def test_f14_undecodable_and_huge_replies_give_short_messages() -> None:
    class Raw(Emulator):
        def receive(self, data: bytes) -> bytes:
            return b"\xff" * 200_000 + b"\n" if data.startswith(b"RT") else b""

    cls = define(BATH)
    dev = cls("dev", transport=EmulatedTransport(Raw(), timeout_s=0.2))
    await dev.connect()
    with pytest.raises(LabmuxError) as info:
        await dev.read("temperature_c")
    assert len(info.value.message) < 2000


async def test_f14_secret_options_are_not_shown() -> None:
    text = widget(
        "description: Log in.\nrisk: low\nsend: 'PASS {password}'",
        "options: {password: {type: string, pattern: '[a-z]+', secret: true, default: hunter, description: P.}}\n"
        'transport: {forbidden_in_values: "\\r\\n;"}',
    )
    cls = define(text)
    with pytest.raises(ConfigurationError) as info:
        cls("dev", transport=EmulatedTransport(ScriptedEmulator({})), options={"password": "NOT-ok"})
    assert "NOT-ok" not in str(info.value) and "NOT-ok" not in str(info.value.details)


# ---------------------------------------------------------------- F15: options and numbers


def test_f15_numeric_option_enum_is_enforced() -> None:
    text = BATH.replace(
        "capabilities:",
        "options: {address: {type: integer, enum: [1, 2], default: 1, description: A.}}\ncapabilities:",
    ).replace('"SS {temperature_c:.2f}"', '"SS{address} {temperature_c:.2f}"')
    cls = define(text)
    for bad in (3, True):
        with pytest.raises(ConfigurationError):
            cls("dev", transport=EmulatedTransport(ScriptedEmulator({})), options={"address": bad})
    assert cls("dev", transport=EmulatedTransport(ScriptedEmulator({})), options={"address": 2})


@pytest.mark.parametrize(
    ("value", "sent"),
    [(1e-05, "SS 0.00001"), (0.30000000000000004, "SS 0.3"), (-0.0, "SS 0.0"), (30, "SS 30.0")],
)
async def test_f15_numbers_without_a_format_are_plain_digits(value: float, sent: str) -> None:
    dev, emulator = device(
        define(BATH.replace('"SS {temperature_c:.2f}"', '"SS {temperature_c}"')), {"SO 1": "OK"}
    )
    await dev.connect()
    await dev.invoke("set_temperature", {"temperature_c": value})
    assert received(emulator)[0] == sent


# ---------------------------------------------------------------- DD-01: check and spec from a terminal


def test_dd01_check_and_spec_commands(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["check", str(DEFINITIONS / "scpi_power_supply.yaml")]) == 0
    assert "checks passed" in capsys.readouterr().out
    broken = tmp_path / "b.yaml"
    broken.write_text(BATH.replace("description:", "descripton:"))
    assert main(["check", str(broken)]) == 1
    out = capsys.readouterr().out
    assert "did you mean 'description'" in out and "(line " in out
    assert main(["spec", "pumping"]) == 0
    out = capsys.readouterr().out
    assert "param flow_rate_ml_min: number, mL/min, > 0 to 100000" in out
    assert "one of forward, reverse" in out and "result pumped_volume_ml" in out
    assert main(["spec", "pumpin"]) == 1
    assert "did you mean 'pumping'" in capsys.readouterr().out
    assert main([]) == 2


def test_dd01_docs_name_commands_that_exist(capsys: pytest.CaptureFixture[str]) -> None:
    # When DD-01 was found the docs named a 'labmux check' that did not exist; now the CLI forwards
    # 'check --driver' and 'spec' to this module, and the docs and the shipped files name those.
    from labmux.cli import main as labmux_main

    text = DOCS.read_text()
    assert "labmux check --driver" in text and "labmux spec stirring" in text
    assert labmux_main(["spec", "stirring"]) == 0
    assert "command start_stirring" in capsys.readouterr().out
    for path in DEFINITIONS.glob("*.yaml"):
        assert "labmux check --driver" in path.read_text()
        assert labmux_main(["check", "--driver", str(path)]) == 0
        assert "All checks passed" in capsys.readouterr().out


# ---------------------------------------------------------------- DD-02: checks that expect an error


async def test_dd02_check_with_error_must_send_every_listed_message() -> None:
    text = BATH + (
        "checks:\n"
        "  - call: set_temperature\n"
        "    params: {temperature_c: 30}\n"
        '    exchange: [["SS 30.00", null], ["SO 1", "ERR 3"], ["SO 0", "OK"], ["CLEANUP", null]]\n'
        '    error: "setpoint refused"\n'
    )
    results = await run_checks(define(text))
    assert not results[0].passed
    assert "never sent 'CLEANUP'" in str(results[0])


# ---------------------------------------------------------------- DD-03: on_failure


@pytest.mark.parametrize(
    ("on_failure", "sent", "words"),
    [
        (None, ["SS 30.00", "SO 1", "SO 0"], "sent its stop steps ('SO 0')"),
        ("nothing", ["SS 30.00", "SO 1"], "Nothing was sent after this failure"),
        ('[{send: "SS 20.00"}]', ["SS 30.00", "SO 1", "SS 20.00"], "on_failure steps ('SS 20.00')"),
    ],
)
async def test_dd03_on_failure(on_failure: str | None, sent: list[str], words: str) -> None:
    text = BATH
    if on_failure is not None:
        text = text.replace(
            "    unsupported: [ramp_rate_c_min]\n",
            f"    unsupported: [ramp_rate_c_min]\n    on_failure: {on_failure}\n",
        )
    dev, emulator = device(define(text), {"SO 1": "ERR 3", "SO 0": "OK"})
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_temperature", {"temperature_c": 30})
    assert received(emulator) == sent
    assert words in info.value.message


# ---------------------------------------------------------------- DD-04: transport defaults reach tcp


def test_dd04_file_transport_defaults_reach_a_tcp_transport(tmp_path: Path) -> None:
    path = tmp_path / "bath.yaml"
    path.write_text(
        BATH.replace(
            "errors:",
            'transport:\n  types: [serial, tcp]\n  defaults: {write_termination: "\\r", read_termination: "\\r", '
            "timeout_s: 1.5}\nerrors:",
        )
    )
    config = {
        "devices": {
            "bath": {"driver": str(path), "transport": {"type": "tcp", "host": "127.0.0.1", "port": 1}}
        }
    }
    lab = build_lab(config, base_dir=tmp_path)
    transport = lab.device("bath").transport
    assert isinstance(transport, StreamTransport)
    assert transport.write_termination == "\r"
    assert transport.read_termination == "\r"
    assert transport.timeout_s == 1.5


# ---------------------------------------------------------------- DD-05: rehearsal


async def test_dd05_the_documented_rehearsal_works(tmp_path: Path) -> None:
    text = DOCS.read_text()
    stirrer = re.findall(r"```yaml\n(# labmux-driver\n.*?)```", text, flags=re.S)[0]
    path = tmp_path / "os20_stirrer.yaml"
    path.write_text(stirrer)
    cls = load_driver_file(path)
    instrument = ScriptedEmulator(
        {"VER?": "OS-20 V2.1", "SPD 400": "OK", "SPD 0": "OK", "SPD?": "398"},
        command_termination="\r",
        reply_termination="\r",
    )
    transport = EmulatedTransport(instrument, write_termination="\r", read_termination="\r")
    stirrer_1 = cls("stirrer_1", transport=transport)
    await stirrer_1.connect()
    await stirrer_1.invoke("start_stirring", {"speed_rpm": 400})
    assert await stirrer_1.read("stirring_speed_rpm") == 398.0
    await stirrer_1.stop()
    assert instrument.received == ["VER?", "SPD 400", "SPD?", "SPD 0"]
    assert "does **not** use your file" in text


# ---------------------------------------------------------------- DD-06: hexadecimal and bits


async def test_dd06_hex_fields_bits_and_int_with_a_base() -> None:
    text = (
        HEAD
        + """
transport: {queries_end_with: "?"}
capabilities: []
extensions:
  properties:
    door_open:
      description: Door switch.
      type: boolean
      query: "ST?"
      parse: "S{status:x}"
      value: bit(status, 3) == 1
    raw_tenths_c:
      description: Raw.
      type: number
      unit: degC
      query: "RAW?"
      parse: "{raw:w}"
      value: int(raw, 16) / 10
"""
    )
    dev, _ = device(define(text), {"ST?": "S0A", "RAW?": "00FA"})
    await dev.connect()
    assert await dev.read("door_open") is True
    assert await dev.read("raw_tenths_c") == 25.0
    assert "int(x) takes one value" in problems(text.replace("int(raw, 16)", "int(raw, 16, 2)"))


# ---------------------------------------------------------------- DD-07: scope of error replies, codes


async def test_dd07_error_replies_can_be_switched_off_and_codes_compare_as_numbers() -> None:
    text = BATH.replace('match: "ERR {code:d}"', "match: '/ERR (?P<code>[0-9]+)/'").replace(
        'target_temperature_c: {query: "RS", parse: "{value:f}"}',
        'target_temperature_c: {query: "RS", parse: "{word:w} {value:f}", error_replies: false}',
    )
    dev, _ = device(define(text), {"SO 1": "ERR 03", "RS": "ERR 37.5"})
    await dev.connect()
    with pytest.raises(DeviceError, match="error 03: setpoint refused"):
        await dev.invoke("set_temperature", {"temperature_c": 30})
    assert await dev.read("target_temperature_c") == 37.5


# ---------------------------------------------------------------- DD-08: conversion with options


async def test_dd08_scale_from_an_option_and_value_expressions() -> None:
    text = BATH.replace(
        "capabilities:",
        "options: {tenths: {type: boolean, default: false, description: Replies in tenths.}}\ncapabilities:",
    ).replace(
        'temperature_c: {query: "RT", parse: "{value:f}"}',
        'temperature_c: {query: "RT", parse: "{value:f}", scale: "0.1 if tenths else 1"}',
    )
    dev, _ = device(define(text), {"RT": "375"}, options={"tenths": True})
    await dev.connect()
    assert await dev.read("temperature_c") == pytest.approx(37.5)


# ---------------------------------------------------------------- DD-09 / DD-10: expressions


@pytest.mark.parametrize(
    ("template", "params", "sent"),
    [
        ("SS {temperature_c if temperature_c > 0 else 0:.1f}", {"temperature_c": -5}, "SS 0.0"),
        ("SS {round(temperature_c * 10):+05d}", {"temperature_c": 37.5}, "SS +0375"),
        ("SS {round(temperature_c):d}", {"temperature_c": 2.5}, "SS 3"),
        ("SS {round(temperature_c):d}", {"temperature_c": -0.5}, "SS -1"),
        ("SS {(temperature_c > 50 or 7):d}", {"temperature_c": 20}, "SS 7"),
    ],
)
async def test_dd09_dd10_expressions(template: str, params: dict[str, Any], sent: str) -> None:
    dev, emulator = device(define(BATH.replace("SS {temperature_c:.2f}", template)), {"SO 1": "OK"})
    await dev.connect()
    await dev.invoke("set_temperature", params)
    assert received(emulator)[0] == sent


def test_dd10_d_field_with_decimals_is_warned_about() -> None:
    cls = define(BATH.replace("SS {temperature_c:.2f}", "SS {temperature_c:d}"))
    assert any("{round(temperature_c):d}" in w for w in cls.definition_warnings)  # type: ignore[attr-defined]


# ---------------------------------------------------------------- DD-11: error messages


def test_dd11_messages_are_clear(tmp_path: Path) -> None:
    wide = problems(BATH + "limits:\n  set_temperature: {temperature_c: {max: 4000}}\n")
    assert "wider than the capability allows" in wide and "narrow it or delete it" in wide
    assert "looser" not in wide
    cascade = problems(BATH.replace("[temperature_control]", "[temprature_control]"))
    assert cascade.count("\n  - ") == 1 and "did you mean 'temperature_control'" in cascade
    with pytest.raises(ConfigurationError) as info:
        define(BATH.replace("vendor", "x").replace("description:", "descripton:"))
    assert info.value.message.endswith("\n")
    path = tmp_path / "b.yaml"
    path.write_text(BATH.replace('    expect: "OK"\nstop:', '    expect: "OK"\n    bogus: 1\nstop:'))
    with pytest.raises(ConfigurationError, match=r"bogus \(line \d+\)"):
        load_driver_file(path)


# ---------------------------------------------------------------- DD-12: what a beginner needs


def test_dd12_capabilities_outline_and_shipped_names() -> None:
    outline = capability_outline("temperature_control")
    assert "command set_temperature [required" in outline and "param temperature_c" in outline
    assert registry.get("drivers", "namur.hotplate_stirrer") is not None
    assert registry.get("drivers", "scpi.power_supply") is not None
    with pytest.raises(ConfigurationError) as info:
        capability_outline("nope")
    assert info.value.hint


# ---------------------------------------------------------------- schema and docs stay in step


def test_schema_knows_the_new_keys() -> None:
    schema = driver_json_schema()
    command = schema["properties"]["commands"]["additionalProperties"]["properties"]
    assert "on_failure" in command
    assert "error_replies" in schema["$defs"]["step"]["properties"]
    prop = schema["properties"]["properties"]["additionalProperties"]["properties"]
    assert {"value", "error_replies", "scale"} <= set(prop)
    assert "secret" in schema["$defs"]["option"]["properties"]
    assert "max_length" in schema["$defs"]["value"]["properties"]
    assert "state_after" in schema["properties"]["checks"]["items"]["properties"]
    text = DOCS.read_text()
    for key in (
        "on_failure",
        "error_replies",
        "state_after",
        "max_length",
        "secret",
        "accept_maturity",
        "{name:x}",
    ):
        assert key in text, key


# ================================================================ verification round: what was still open
#
# Each test below is a reproducer of the independent verification (findings still open, and the
# problems the first fix round introduced), turned into a regression test.

NO_RULES = BATH.replace(
    'errors:\n  replies:\n    - match: "ERR {code:d}"\n      message: "the bath reported error {code}"\n'
    "      codes: {3: setpoint refused}\n",
    "",
)
STOP = 'stop:\n  - {query: "SO 0", expect: "OK"}\n'


class Bath(LineEmulator):
    """A bath with a heater: silent on a new setpoint unless told to acknowledge it."""

    def __init__(self, *, acknowledges: bool = False, refuse: dict[str, str] | None = None) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setpoint = 20.0
        self.heater_on = False
        self.acknowledges = acknowledges
        self.refuse = refuse or {}

    def handle(self, line: str) -> str | None:
        self.lines.append(line)
        if line in self.refuse:
            return self.refuse[line]
        if line.startswith("SS "):
            self.setpoint = float(line[3:])
            return "OK" if self.acknowledges else None
        if line in ("SO 0", "SO 1"):
            self.heater_on = line == "SO 1"
            return "OK"
        return {"RT": "21.3", "RS": f"{self.setpoint:.1f}"}.get(line)


#: When a piece of a reply arrives, by what the driver does on the line rather than by a clock
#: (see CuedLine): so that what must come late is late, and what must come in time is in time,
#: however slowly the computer runs.
SOON = "soon"  # while the driver listens: at the next read that waits for input
LATE = "late"  # once the read that waited for the request has ended: at the next read that waits


class CuedLine(EmulatedTransport):
    """An emulated line on which pieces of a reply can arrive by cue (:data:`SOON`, :data:`LATE`).

    A piece cued :data:`SOON` arrives at the next read that waits for input - one with a time limit
    above zero, not a look at what is there already.  One cued :data:`LATE` arrives only after the
    read that was waiting for its request has ended (with what it read, or at its time limit), at
    the next read that waits.  Either kind still on its way when the next request is written
    arrives just after that request went out, ahead of its answer.
    """

    def __init__(self, emulator: Emulator, **kwargs: Any) -> None:
        super().__init__(emulator, **kwargs)
        self._coming: list[tuple[bytes, bool]] = []  # (piece, may arrive now), in order

    def cue(self, when: str, piece: bytes) -> None:
        assert when in (SOON, LATE), when
        self._coming.append((piece, when == SOON))

    def _arrive(self, *, everything: bool) -> None:
        while self._coming and (everything or self._coming[0][1]):
            self.inject(self._coming.pop(0)[0])

    def _request_written(self) -> None:
        """Call at the start of ``_write``: what is still on its way arrives with this request."""
        self._arrive(everything=True)

    async def _heard(self, read: Any) -> bytes:
        if self.current_timeout_s:  # a read that waits
            self._arrive(everything=False)
        try:
            data: bytes = await read
        finally:  # the read is over: what was cued late may come now
            self._coming = [(piece, True) for piece, _ in self._coming]
        return data

    async def _read_until(self, terminator: bytes) -> bytes:
        return await self._heard(super()._read_until(terminator))

    async def _read_exactly(self, count: int) -> bytes:
        return await self._heard(super()._read_exactly(count))


class SlowLine(CuedLine):
    """A line on which each reply arrives after a delay or by cue, and which resynchronises like a
    real one.

    ``lines`` maps a message to its answers, one ``[(when, reply), ...]`` per time it is sent
    (the last one repeats), ``when`` being a delay in seconds or a cue (:class:`CuedLine`);
    anything else is answered by the emulator at once.  Unlike a plain emulated transport, it
    resynchronises by waiting for silence.
    """

    def __init__(
        self, emulator: Emulator, lines: dict[str, list[list[tuple[float | str, str]]]], **kwargs: Any
    ) -> None:
        super().__init__(emulator, **kwargs)
        self.lines = lines

    async def _write(self, data: bytes) -> None:
        self._request_written()
        text = data.decode().rstrip("\n")
        script = self.lines.get(text)
        replies = (script.pop(0) if len(script) > 1 else script[0]) if script else None
        if replies is None:
            reply = self.emulator.receive(data)
            replies = [(0.0, reply.decode().rstrip("\n"))] if reply else []
        loop = asyncio.get_running_loop()
        for when, line in replies:
            piece = (line + "\n").encode()
            if isinstance(when, str):
                self.cue(when, piece)
            elif when <= 0:
                self.inject(piece)
            else:
                loop.call_later(when, self.inject, piece)

    async def _resync(self) -> bytes | None:
        return await StreamTransport._resync(self)


async def test_v_regression_an_answer_to_a_send_does_not_shift_later_replies() -> None:
    """v06c: the bath acknowledges 'SS 30.00', which the file sends with send: (no queries_end_with)."""
    bath = Bath(acknowledges=True)
    dev, _ = device(define(NO_RULES), bath)
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("set_temperature", {"temperature_c": 30})
    assert "answered 'OK' to 'SS 30.00'" in info.value.message
    assert "SO 1" not in bath.lines and bath.lines[-1] == "SO 0"  # nothing more, then the stop
    for _ in range(3):  # every later reply belongs to its own request
        assert await dev.read("temperature_c") == 21.3
        assert await dev.read("target_temperature_c") == 30.0


async def test_v_regression_a_reply_that_does_not_parse_resynchronises_the_line() -> None:
    """An extra line taken for the next answer must not leave the driver one step behind."""
    # 'ALARM' arrives after RS was asked (or it would be dropped as input nobody asked for) and
    # before RS's answer, which comes only after the driver has given up on RS.
    timing: dict[str, list[list[tuple[float | str, str]]]] = {
        "RT": [[(0.0, "21.3"), (LATE, "ALARM")], [(0.0, "21.3")]],  # once, an extra line after it
        "RS": [[(LATE, "80.0")], [(0.0, "80.0")]],
    }
    transport = SlowLine(ScriptedEmulator({}), timing, timeout_s=0.3, resync_settle_s=0.12)
    dev = define(NO_RULES)("dev", transport=transport)
    assert isinstance(dev, DeclarativeDevice)
    await dev.connect()
    assert await dev.read("temperature_c") == 21.3
    with pytest.raises(DeviceError, match="ALARM"):
        await dev.read("target_temperature_c")  # 'ALARM' comes first and is not a number
    # The answer to RS arrives after RT was asked: without resynchronising it would be the reading.
    assert await dev.read("temperature_c") == 21.3
    assert await dev.read("target_temperature_c") == 80.0


@pytest.mark.parametrize("when", [None, SOON])
async def test_v_f06_error_answer_to_the_last_send_fails_that_command(when: str | None) -> None:
    """v06: an error line answering the last send: belongs to that command, not to the next one."""
    text = BATH + "extensions:\n  commands:\n    beep: {description: Beep., risk: low, send: BEEP}\n"
    bath = Bath(refuse={"BEEP": "ERR 4"})
    cls = define(text)
    if when is None:  # at once
        dev, _ = device(cls, bath)
    else:  # while the driver listens after the send
        slow: dict[str, list[list[tuple[float | str, str]]]] = {
            "BEEP": [[(when, "ERR 4")]],
            "SO 0": [[(when, "OK")]],
        }
        transport = SlowLine(bath, slow, timeout_s=0.2, resync_settle_s=0.1)
        dev = cls("dev", transport=transport)  # type: ignore[assignment]
    await dev.connect()
    with pytest.raises(DeviceError) as info:
        await dev.invoke("beep", {})
    assert "error 4" in info.value.message and "'BEEP'" in info.value.message
    await dev.invoke("stop_temperature_control", {})  # not blamed for the beep
    assert bath.heater_on is False


async def test_v_f06_namur_stop_refused_by_the_instrument_is_not_confirmed() -> None:
    """v06b: a hotplate answers -85 to STOP_1 and STOP_4: the stop must not report success."""
    cls = load_driver_file(DEFINITIONS / "namur_hotplate_stirrer.yaml")
    plate = ScriptedEmulator({"IN_NAME": "RCT digital", "STOP_1": "-85", "STOP_4": "-85"})
    dev, _ = device(cls, plate)
    await dev.connect()
    with pytest.raises(DeviceError, match="wrong command order") as info:
        await dev.stop()
    assert plate.received[-2:] == ["STOP_1", "STOP_4"]  # every stop step was still sent
    assert "STOP_1" in info.value.message


def test_v_f01_extension_property_needs_the_rule_for_queries() -> None:
    """v01b/v01c: a reading that acts ('HEAT 1') is read without approval, even during an emergency stop."""
    prop = (
        "extensions:\n  properties:\n    heater_ready:\n      description: Ready.\n      type: string\n"
        "      query: 'HEAT 1'\n      parse: '{value}'\n"
    )
    message = problems(BATH + prop)
    assert "extensions.properties.heater_ready" in message and "queries_end_with" in message
    only = HEAD + "capabilities: []\n" + prop  # nothing that acts, so no stop: was needed
    assert "queries_end_with" in problems(only)
    rule = "transport: {queries_end_with: '?'}\n"
    assert "does not end with '?'" in problems(HEAD + rule + "capabilities: []\n" + prop)
    assert define(HEAD + rule + "capabilities: []\n" + prop.replace("'HEAT 1'", "'HEAT?'"))


def test_v_f01_identify_and_error_queue_may_not_act() -> None:
    message = problems(BATH + "identify: {query: 'SO 1', parse: '{model}'}\n")
    assert "identify.query" in message and "acts on the instrument" in message
    queue = (
        "errors:\n  after_command: {query: 'SO 1', parse: '{code:d}', empty_when: code == 0, "
        "message: 'error {code}'}\n"
    )
    message = problems(NO_RULES + queue)
    assert "errors.after_command.query" in message and "acts on the instrument" in message


SUPPLY = HEAD.replace("acme.thermo_bath", "acme.supply") + textwrap.dedent(
    """
    state: {lim: 0}
    capabilities: [power_supply]
    properties:
      output_enabled: {query: "OUTP?", parse: "{value:w}", map: {"0": false, "1": true}}
      output_voltage_v: {query: "MEAS:VOLT?"}
      output_current_a: {query: "MEAS:CURR?"}
      target_voltage_v: {query: "VOLT?"}
      current_limit_a: {query: "CURR?"}
    commands:
      set_output:
        steps:
          - send: "VOLT {voltage_v:.3f}"
          - set: {lim: current_limit_a}
      enable_output: {send: "OUTP ON"}
      disable_output: {send: "OUTP OFF"}
    stop: [{send: "OUTP OFF"}]
    """
)

STIRRER = HEAD.replace("acme.thermo_bath", "acme.stirrer") + textwrap.dedent(
    """
    capabilities: [stirring]
    properties:
      stirring_speed_rpm: {query: "RPM?"}
    commands:
      start_stirring:
        steps:
          - send: "RPM {speed_rpm:.0f}"
          - send: "RUN"
          - wait_s: duration_s
            when: duration_s != null
      stop_stirring: {send: "HALT"}
    stop: [{send: "HALT"}]
    """
)


def test_v_f03_parameter_kept_only_in_state_that_nothing_sends_is_refused() -> None:
    """v03: set: {lim: current_limit_a} with nothing that sends lim: the limit never reaches the supply."""
    message = problems(SUPPLY)
    assert "'current_limit_a' is never sent" in message and "'lim'" in message
    sends_it = SUPPLY.replace(
        'enable_output: {send: "OUTP ON"}',
        'enable_output: {steps: [{send: "CURR {lim:.3f}"}, {send: "OUTP ON"}]}',
    )
    assert define(sends_it)


def test_v_f03_a_wait_counts_only_when_a_message_follows_it() -> None:
    message = problems(STIRRER)  # waits, then returns while the stirrer keeps going
    assert "'duration_s' is never sent" in message
    timed = STIRRER.replace(
        "        when: duration_s != null\n",
        "        when: duration_s != null\n      - send: HALT\n        when: duration_s != null\n",
    )
    assert define(timed)


def test_v_f03_a_value_that_cannot_change_the_message_is_not_used() -> None:
    text = SUPPLY.replace("state: {lim: 0}\n", "").replace(
        '      - send: "VOLT {voltage_v:.3f}"\n      - set: {lim: current_limit_a}\n',
        '      - send: "VOLT {voltage_v + 0 * current_limit_a:.3f}"\n',
    )
    assert "'current_limit_a' is never sent" in problems(text)
    used = text.replace("0 * current_limit_a", "current_limit_a - current_limit_a + 0 * voltage_v")
    assert "'current_limit_a' is never sent" in problems(used)


@pytest.mark.parametrize(
    "stop",
    [
        '{query: "SO 0", expect: "{x}"}',
        '{query: "SO 0", expect: "/[ -~]*/"}',
        '{query: "SO 0", parse: "{x}", verify: "true"}',
        '{query: "SO 0", parse: "{x}", verify: "x == x"}',
        '{query: "SO 0", parse: "{x:f}", verify: "x == x or x != x"}',
        '{query: "SO 0", parse: "{x:f}", verify: "abs(x) >= 0"}',
        # Rejects only long lines: 'ERR 7' or '-85' would still pass for a confirmation.
        '{query: "SO 0", expect: "/.{0,40}/"}',
    ],
)
def test_v_f07_a_stop_confirmation_that_accepts_every_reply_is_refused(stop: str) -> None:
    message = problems(BATH.replace(STOP, f"stop: [{stop}]\n"))
    assert "stop.steps[0]" in message and "cannot fail" in message


@pytest.mark.parametrize(
    "stop",
    [
        '{query: "SO 0", expect: "OK"}',
        '{query: "SO 0", parse: "{x:f}", verify: "x == 0"}',
        '{query: "SO 0", parse: "{state:w} {channel:d}", verify: "state == \'OFF\'"}',
        '{send: "SO 0"}',
    ],
)
def test_v_f07_a_stop_confirmation_that_can_fail_loads(stop: str) -> None:
    assert define(BATH.replace(STOP, f"stop: [{stop}]\n"))


async def test_v_failed_command_resets_state_to_the_values_at_connect() -> None:
    """Not to what it was before the command: the documented, deliberately broad reset."""
    cls = load_driver_file(DEFINITIONS / "scpi_power_supply.yaml")
    queue: list[str] = []
    supply = ScriptedEmulator(
        {"*IDN?": "A,B,C,D", "SYST:ERR?": lambda _line: queue.pop(0) if queue else '0,"No error"'}
    )
    dev, _ = device(cls, supply)
    await dev.connect()
    await dev.invoke("set_output", {"voltage_v": 5, "current_limit_a": 1})
    await dev.precheck("enable_output", {})  # setpoints were given
    queue.extend(['-221,"Settings conflict"', '0,"No error"'])
    with pytest.raises(DeviceError) as info:
        await dev.invoke("enable_output", {})
    assert info.value.details["after_failure"]["state"] == "reset to the values at connect"
    with pytest.raises(InterlockError, match="call set_output first"):
        await dev.precheck("enable_output", {})
    assert "not to what it was before the command" in DOCS.read_text()


def test_v_messages_do_not_name_internal_classes(tmp_path: Path) -> None:
    path = tmp_path / "bath.yaml"
    path.write_text(BATH.replace('{query: "SO 0", expect: "OK"}', '{query: "SO 0", expect: 010}'))
    with pytest.raises(ConfigurationError) as info:
        load_driver_file(path)
    assert "_YamlInt" not in info.value.message and "010" in info.value.message


async def test_v_check_that_sends_another_message_reports_the_mismatch_only() -> None:
    text = BATH + (
        "checks:\n  - call: set_temperature\n    params: {temperature_c: 30}\n"
        '    exchange: [["XX", null]]\n    error: "setpoint refused"\n'
    )
    [result] = await run_checks(define(text))
    assert not result.passed
    assert "the check expects 'XX'" in str(result)
    assert "_ExchangeMismatchError" not in str(result) and "did not foresee" not in str(result)


def test_v_invalid_option_errors_have_a_hint() -> None:
    text = BATH.replace(
        "capabilities:",
        "options: {address: {type: integer, enum: [1, 2, 4], default: 1, description: A.}}\ncapabilities:",
    ).replace('"SS {temperature_c:.2f}"', '"SS{address} {temperature_c:.2f}"')
    cls = define(text)
    with pytest.raises(ConfigurationError) as info:
        cls("dev", transport=EmulatedTransport(ScriptedEmulator({})), options={"address": 3})
    assert info.value.hint and "address: one of 1, 2, 4" in info.value.hint


# ---------------------------------------------------------------- second verification: replies and stops


class Wire(CuedLine):
    """A line like a real one: replies come after a delay, possibly in pieces; resynchronises by silence.

    ``script`` maps a message to the raw pieces that answer it, ``[(when, bytes), ...]`` (one list
    per time it is sent; the last repeats), ``when`` being a delay in seconds or a cue
    (:class:`CuedLine`); anything else is answered by the emulator after ``latency``.
    :meth:`later` makes bytes arrive by themselves.
    """

    def __init__(
        self,
        emulator: Emulator,
        script: dict[str, list[list[tuple[float | str, bytes]]]] | None = None,
        *,
        latency: float = 0.002,
        **kwargs: Any,
    ) -> None:
        super().__init__(emulator, **kwargs)
        self.script = script or {}
        self.latency = latency
        self.wire: list[str] = []

    async def _write(self, data: bytes) -> None:
        self._request_written()
        text = data.decode().removesuffix(self.write_termination)
        self.wire.append(text)
        plan = self.script.get(text)
        reply = self.emulator.receive(data)
        pieces = (plan.pop(0) if len(plan) > 1 else plan[0]) if plan else None
        if pieces is None:
            pieces = [(self.latency, reply)] if reply else []
        for when, chunk in pieces:
            if isinstance(when, str):
                self.cue(when, chunk)
            else:
                self.later(when, chunk)

    def later(self, delay: float, chunk: bytes) -> None:
        asyncio.get_running_loop().call_later(delay, self.inject, chunk)

    async def _resync(self) -> bytes | None:
        return await StreamTransport._resync(self)


class Plate(LineEmulator):
    """A NAMUR hotplate stirrer; ``silent`` makes it stop answering."""

    def __init__(self) -> None:
        super().__init__(command_termination=" \r\n", reply_termination="\r\n")
        self.lines: list[str] = []
        self.silent = False

    def handle(self, line: str) -> str | None:
        self.lines.append(line)
        if self.silent:
            return None
        if line == "IN_NAME":
            return "RCT digital"
        return {"IN_PV_2": "23.5 2", "IN_SP_1": "60.0 1", "IN_PV_4": "0.0 4"}.get(line)


def namur(
    script: dict[str, list[list[tuple[float | str, bytes]]]] | None = None,
    *,
    timeout_s: float = 0.2,
    settle_s: float = 0.03,
) -> tuple[DeclarativeDevice, Wire, Plate]:
    plate = Plate()
    wire = Wire(
        plate,
        script,
        timeout_s=timeout_s,
        write_termination=" \r\n",
        read_termination="\r\n",
        resync_settle_s=settle_s,
        resync_timeout_s=0.5,
    )
    dev = load_driver_file(DEFINITIONS / "namur_hotplate_stirrer.yaml")("dev", transport=wire)
    assert isinstance(dev, DeclarativeDevice)
    return dev, wire, plate


def bench(dev: Device, stop_timeout_s: float = 2.0) -> tuple[Lab, CallContext]:
    lab = Lab("bench")
    lab.policy.stop_timeout_s = stop_timeout_s
    lab.add_device(dev)
    return lab, CallContext(actor="model", source="test", approver=Approver(True))


@pytest.mark.parametrize("tail", [LATE, 1.0], ids=["at-the-next-read", "after-the-listen"])
@pytest.mark.parametrize("refused", ["STOP_1", "STOP_4"])
async def test_v2_a_refusal_split_across_the_listen_is_not_a_confirmed_stop(
    refused: str, tail: str | float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'-8' within the listen after the send, '5' after it: the stop was refused all the same."""
    # A line that has begun within the listen (0.1 s) is read to its end within a limit of its own
    # (_LATE_QUIET_STOP_S), not within what is left of the listen.  With tail=1.0 the '5' comes a
    # second after the request, long after the listen has ended; the line's own limit is raised to
    # 5 s here so that a busy computer cannot make that second look too late.
    monkeypatch.setattr("labmux.declarative._LATE_QUIET_STOP_S", 5.0)
    dev, wire, _ = namur({refused: [[(SOON, b"-8"), (tail, b"5\r\n")]]}, timeout_s=10.0, settle_s=0.1)
    lab, _ = bench(dev, stop_timeout_s=30.0)
    async with lab:
        report = await lab.emergency_stop("test", ctx=CallContext(actor="pat", source="test"))
    outcome = report["devices"]["dev"]
    assert outcome["outcome"] == "failed"
    assert "wrong command order" in outcome["error"] and f"'{refused}'" in outcome["error"]
    assert wire.wire[-2:] == ["STOP_1", "STOP_4"]  # every stop step still went out


async def test_v2_a_line_that_begins_before_a_query_is_dropped_whole() -> None:
    """Half a stray line is there when the query goes out, the rest comes after: not the answer."""
    dev, wire, _ = namur()
    await dev.connect()
    wire.inject(b"99.")
    wire.later(0.001, b"9 2\r\n")
    assert await dev.read("temperature_c") == 23.5
    assert await dev.read("temperature_c") == 23.5


async def test_v2_an_emergency_stop_does_not_wait_for_a_read_of_a_silent_instrument() -> None:
    """After a short grace the read gives way; its own time limit (10 s) is not waited for."""
    dev, wire, plate = namur(timeout_s=10.0)
    vars(dev)["_sleep"] = lambda seconds: asyncio.sleep(min(seconds, 0.05))
    lab, _ = bench(dev, stop_timeout_s=5.0)
    async with lab:
        plate.silent = True
        sent = len(wire.wire)
        reading = asyncio.create_task(lab.read("dev", ["temperature_c"]))
        async with asyncio.timeout(10):  # the read has asked, and waits for the answer
            while "IN_PV_2" not in wire.wire[sent:]:
                await asyncio.sleep(0.005)
        started = time.perf_counter()
        report = await lab.emergency_stop("test", ctx=CallContext(actor="pat", source="test"))
        took = time.perf_counter() - started
        values = await reading
    assert report["devices"]["dev"] == {"outcome": "stopped"}
    assert took < 5.0, took  # the grace (0.5 s) and the stop, not the read's time limit first
    assert "interrupted by a stop" in values["temperature_c"]["error"]["message"]
    assert wire.wire[-2:] == ["STOP_1", "STOP_4"]


async def test_v2_a_stop_waits_for_the_line_and_holds_it_to_the_end() -> None:
    """A stop that finds the line held waits for it (it used to give up after the transport's time
    limit), and a read waiting for the line does not come between its messages (it used to come
    in the stop's wait_s and leave STOP_4 unsent)."""
    dev, wire, _ = namur()
    vars(dev)["_sleep"] = lambda seconds: asyncio.sleep(min(seconds, 0.05))
    await dev.connect()
    transport = dev.transport
    assert isinstance(transport, StreamTransport)

    async def hold() -> None:
        async with transport.exclusive():
            await asyncio.sleep(0.3)  # longer than the transport's time limit (0.2 s)

    holder = asyncio.create_task(hold())
    await asyncio.sleep(0.01)
    stopping = asyncio.create_task(dev.stop())
    await asyncio.sleep(0.01)
    reading = asyncio.create_task(dev.read("temperature_c"))  # waits for the line after the stop
    await stopping
    await holder
    with contextlib.suppress(LabmuxError):
        await reading
    stops = [i for i, line in enumerate(wire.wire) if line.startswith("STOP_")]
    assert [wire.wire[i] for i in stops] == ["STOP_1", "STOP_4"] and stops[1] == stops[0] + 1


@pytest.mark.parametrize("settle_s", [0.03, None], ids=["short-settle", "default-settings"])
async def test_v2_scpi_emergency_stop_during_a_slow_answer_is_confirmed(settle_s: float | None) -> None:
    """SYST:ERR? of set_output takes 0.15 s; an emergency stop meanwhile still gets its confirmation.

    With the transport's default settings (resync_settle_s 0.2) the answer comes while the transport
    resynchronises before OUTP OFF, and is dropped there; with 0.03 s it comes afterwards, while the
    driver waits for it.  Either way it has come, and the line is in step.
    """
    cls = load_driver_file(DEFINITIONS / "scpi_power_supply.yaml")
    supply = ScriptedEmulator({"*IDN?": "ACME,PS,1,1", "SYST:ERR?": '0,"No error"'})
    short = {} if settle_s is None else {"resync_settle_s": settle_s, "resync_timeout_s": 0.5}
    wire = Wire(
        supply,
        {"SYST:ERR?": [[(0.15, b'0,"No error"\n')], [(0.002, b'0,"No error"\n')]]},
        timeout_s=2.0,  # an interrupted answer may take that long; once it has come, the line is in step
        **short,
    )
    dev = cls("dev", transport=wire)
    lab, ctx = bench(dev, stop_timeout_s=5.0)
    async with lab:
        job = asyncio.create_task(
            lab.execute("dev", "set_output", {"voltage_v": 5, "current_limit_a": 1}, ctx=ctx)
        )
        async with asyncio.timeout(10):  # SYST:ERR? has gone out; its answer takes 0.15 s
            while "SYST:ERR?" not in wire.wire[1:]:
                await asyncio.sleep(0.005)
        started = time.perf_counter()
        report = await lab.emergency_stop("test", ctx=CallContext(actor="pat", source="test"))
        took = time.perf_counter() - started
        await job
    assert report["devices"]["dev"] == {"outcome": "stopped"}, report["devices"]
    assert "OUTP OFF" in wire.wire
    assert took < 1.5, took  # not the 2 s that an interrupted answer is waited for at most


# ---------------------------------------------------------------- an emergency stop on a pending query

ERR_OK = b'0,"No error"\n'
ERR_221 = b'-221,"Settings conflict"\n'

#: How the stop comes: the lab's emergency stop (two stop runs at once, then the job's own), or a
#: cancelled command (its stop section, once).
HOW = pytest.mark.parametrize("how", ["emergency-stop", "cancelled-command"])


async def scpi_stop_on_a_pending_query(
    script: dict[str, list[list[tuple[float | str, bytes]]]],
    how: str,
    *,
    stray: bytes = b"",
    text: str | None = None,
    command: str = "set_output",
) -> tuple[dict[str, Any], float, list[str]]:
    """A stop of the SCPI supply while set_output waits for the answer to its SYST:ERR?.

    The transport has its default settings (time limit 2 s, resync_settle_s 0.2, resync_timeout_s 2).
    ``script`` says how the line answers (see :class:`Wire`); the first SYST:ERR? is the one the
    stop interrupts.  ``stray`` arrives by itself at the first read that waits after that SYST:ERR?
    was given up: the transport's resynchronisation before OUTP OFF.  Returns the outcome of the
    stop (as the emergency stop reports it), how long it took, and what went over the line.
    ``text``: the driver file instead of scpi_power_supply.yaml, ``command`` run there (without
    parameters unless it is set_output).
    """
    if text is None:
        cls = load_driver_file(DEFINITIONS / "scpi_power_supply.yaml")
    else:
        cls = load_driver(yaml.safe_load(text), source="<test>")
    supply = ScriptedEmulator({"*IDN?": "ACME,PS,1,1", "SYST:ERR?": '0,"No error"'})
    wire = Wire(supply, script)
    dev = cls("dev", transport=wire)
    assert isinstance(dev, DeclarativeDevice)
    lab, ctx = bench(dev, stop_timeout_s=5.0)
    async with lab:
        params = {"voltage_v": 5, "current_limit_a": 1} if command == "set_output" else {}
        if how == "emergency-stop":
            job = asyncio.create_task(lab.execute("dev", command, params, ctx=ctx))
        else:
            job = asyncio.create_task(dev.invoke(command, params))
        async with asyncio.timeout(10):  # SYST:ERR? has gone out, and waits for its answer
            while "SYST:ERR?" not in wire.wire[1:]:
                await asyncio.sleep(0.005)
        if stray:
            wire.cue(LATE, stray)
        started = time.perf_counter()
        if how == "emergency-stop":
            report = await lab.emergency_stop("test", ctx=CallContext(actor="pat", source="test"))
            outcome = report["devices"]["dev"]
            took = time.perf_counter() - started
            await job
        else:
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            took = time.perf_counter() - started
            failed = dev.last_error
            outcome = (
                {"outcome": "stopped"}
                if failed is None
                else {"outcome": "failed", "error": failed["message"]}
            )
    return outcome, took, wire.wire


@HOW
async def test_v2_scpi_stop_is_confirmed_when_the_answer_it_interrupted_came_during_the_resynchronisation(
    how: str,
) -> None:
    """The interrupted answer arrives while the transport listens for silence before OUTP OFF.

    The resynchronisation drops it.  Before the fix the driver went on waiting for it for its whole
    time limit (2 s) before it read the error queue, longer than the stop may take for that (1.5 s):
    'not confirmed', after 5 s and three stops.
    """
    outcome, took, wire = await scpi_stop_on_a_pending_query(
        {"SYST:ERR?": [[(LATE, ERR_OK)], [(SOON, ERR_OK)]]}, how
    )
    assert outcome == {"outcome": "stopped"}, outcome
    interrupted = wire.index("SYST:ERR?", 1)
    # OUTP OFF is the first message after the interrupted query (nothing waited before it), and
    # the error queue is read after it.
    assert wire[interrupted + 1] == "OUTP OFF" and "SYST:ERR?" in wire[interrupted + 2 :], wire
    assert took < 1.5, took  # the time the stop may take to read the error queue


@HOW
@pytest.mark.parametrize(("head", "tail"), [(b'0,"No', b' error"\n'), (b'0,"No error"', b"\n")])
async def test_v2_scpi_stop_is_confirmed_when_the_resynchronisation_dropped_half_the_interrupted_answer(
    head: bytes, tail: bytes, how: str
) -> None:
    """The resynchronisation drops the beginning of the interrupted answer; the rest comes after
    OUTP OFF, while the driver waits for it.  Together they are the answer: the rest is no line
    nobody asked for (and the answer is not complete before its line end)."""
    outcome, _, wire = await scpi_stop_on_a_pending_query(
        {"SYST:ERR?": [[(LATE, head)], [(SOON, ERR_OK)]], "OUTP OFF": [[(SOON, tail)], []]}, how
    )
    assert outcome == {"outcome": "stopped"}, outcome
    assert wire[wire.index("SYST:ERR?", 1) + 1] == "OUTP OFF"


@HOW
@pytest.mark.parametrize(
    ("owed", "own", "stopped"),
    [(ERR_OK, ERR_221, False), (ERR_221, ERR_OK, True)],
    ids=["owed-would-confirm-a-refused-stop", "owed-would-fail-a-good-stop"],
)
async def test_v2_scpi_an_answer_that_comes_after_the_resynchronisation_is_not_the_stops(
    owed: bytes, own: bytes, stopped: bool, how: str
) -> None:
    """The interrupted SYST:ERR? is answered only after OUTP OFF went out (while the driver waits).

    That answer belongs to the command, not to the stop: the stop's own SYST:ERR? decides.
    """
    outcome, _, wire = await scpi_stop_on_a_pending_query(
        {"SYST:ERR?": [[], [(SOON, own)], [(SOON, ERR_OK)]], "OUTP OFF": [[(SOON, owed)], []]}, how
    )
    if stopped:
        assert outcome == {"outcome": "stopped"}, outcome
    else:
        assert outcome["outcome"] == "failed" and "SCPI error -221" in outcome["error"], outcome
    assert wire[wire.index("SYST:ERR?", 1) + 1] == "OUTP OFF"


@HOW
@pytest.mark.parametrize("where", ["resynchronisation", "drain"])
async def test_v2_scpi_a_line_nobody_asked_for_is_not_taken_for_the_interrupted_answer(
    where: str, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'SRQ' comes while the answer to the interrupted SYST:ERR? is still to come - during the
    resynchronisation before OUTP OFF, or while the driver waits for that answer before it reads
    the error queue.  It has not the answer's shape, so the driver goes on waiting; the answer comes
    only when the next SYST:ERR? is written, ahead of that one's own answer (-221: the stop was
    refused).  Taking 'SRQ' for the answer would make the old answer confirm the stop.
    """
    monkeypatch.setattr("labmux.declarative._STOP_DRAIN_S", 0.6)  # a short test: 2 s are waited for
    script: dict[str, list[list[tuple[float | str, bytes]]]] = {
        "SYST:ERR?": [[], [(SOON, ERR_OK), (SOON, ERR_221)], [(SOON, ERR_OK)]]
    }
    if where == "drain":
        script["OUTP OFF"] = [[(SOON, b"SRQ\n")], []]
    outcome, _, wire = await scpi_stop_on_a_pending_query(
        script, how, stray=b"SRQ\n" if where == "resynchronisation" else b""
    )
    assert outcome["outcome"] == "failed", outcome
    assert "could not be read within 0.6 s after the stop steps" in outcome["error"], outcome
    assert "OUTP OFF" in wire


def stop_query_supply() -> str:
    """The SCPI supply with a stop that confirms itself with a query (OUTP:STAT? must say 0)."""
    raw = yaml.safe_load((DEFINITIONS / "scpi_power_supply.yaml").read_text())
    raw.pop("checks")
    raw["stop"] = [{"send": "OUTP OFF"}, {"query": "OUTP:STAT?", "expect": "0"}]
    return yaml.safe_dump(raw)


def scpi_with_an_unshaped_query() -> str:
    """The SCPI supply with a command whose last query has neither expect: nor parse:."""
    text = (DEFINITIONS / "scpi_power_supply.yaml").read_text()
    raw = yaml.safe_load(text)
    raw.pop("checks")
    raw["extensions"] = {
        "commands": {
            "show": {
                "description": "Show a text, then read one entry of the error queue.",
                "risk": "low",
                "steps": [{"send": "DISP:TEXT HI"}, {"query": "SYST:ERR?"}],
            }
        }
    }
    return yaml.safe_dump(raw)


@HOW
async def test_v2_scpi_a_line_nobody_asked_for_is_no_answer_to_a_query_of_unknown_shape(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interrupted query has no expect: or parse:, so any line could be its answer - and 'SRQ',
    sent by itself, is dropped while the transport resynchronises before OUTP OFF.  That is no
    sign that the answer has come: it comes with the stop's own SYST:ERR?, ahead of that one's
    answer (-221: the stop was refused), and must not confirm the stop."""
    monkeypatch.setattr("labmux.declarative._STOP_DRAIN_S", 0.6)  # a short test: 2 s are waited for
    outcome, _, wire = await scpi_stop_on_a_pending_query(
        {"SYST:ERR?": [[], [(SOON, ERR_OK), (SOON, ERR_221)], [(SOON, ERR_OK)]]},
        how,
        stray=b"SRQ\n",
        text=scpi_with_an_unshaped_query(),
        command="show",
    )
    assert outcome["outcome"] == "failed", outcome
    assert "could not be read within 0.6 s after the stop steps" in outcome["error"], outcome
    assert wire[wire.index("SYST:ERR?") + 1] == "OUTP OFF", wire


@HOW
async def test_v2_scpi_a_line_nobody_asked_for_and_then_the_answer_the_stop_waits_for(how: str) -> None:
    """'SRQ' during the resynchronisation, the interrupted answer after it: the error queue decides."""
    outcome, _, _ = await scpi_stop_on_a_pending_query(
        {"SYST:ERR?": [[], [(SOON, ERR_221)], [(SOON, ERR_OK)]], "OUTP OFF": [[(SOON, ERR_OK)], []]},
        how,
        stray=b"SRQ\n",
    )
    assert outcome["outcome"] == "failed" and "SCPI error -221" in outcome["error"], outcome


@HOW
async def test_v2_scpi_a_resynchronisation_that_ends_in_the_middle_of_a_line_is_no_sign_of_the_answer(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resynchronisation before OUTP OFF drops a whole line of the answer's shape - and then the
    beginning of another ('SR'), whose rest comes later.  The line is not in step: the driver goes
    on waiting, and the rest ('Q') does not become the answer to the stop's SYST:ERR?."""
    monkeypatch.setattr("labmux.declarative._STOP_DRAIN_S", 0.6)  # a short test: 2 s are waited for
    outcome, _, wire = await scpi_stop_on_a_pending_query(
        {"SYST:ERR?": [[], [(SOON, b"Q\n"), (SOON, ERR_OK)], [(SOON, ERR_OK)]]}, how, stray=ERR_OK + b"SR"
    )
    assert outcome["outcome"] == "failed", outcome
    assert "could not be read within 0.6 s after the stop steps" in outcome["error"], outcome
    assert wire[wire.index("SYST:ERR?", 1) + 1] == "OUTP OFF", wire


async def test_v2_a_hurried_stop_query_makes_nothing_a_resynchronisation_dropped_count() -> None:
    """A read times out; its answer is dropped while the transport resynchronises before OUTP OFF.
    The stop is then hurried before its stop query: OUTP:STAT? is written without waiting for its
    answer, which comes 0.3 s later.  Which line answers which can no longer be told, so the next
    read waits for that answer too, and does not take it for its own."""
    cls = load_driver(yaml.safe_load(stop_query_supply()), source="<test>")
    supply = ScriptedEmulator({"*IDN?": "ACME,PS,1,1", "SYST:ERR?": '0,"No error"'})
    wire = Wire(
        supply,
        {"MEAS:VOLT?": [[(LATE, b"12.5\n")], [(0.35, b"12.5\n")]], "OUTP:STAT?": [[(0.3, b"1\n")]]},
        timeout_s=0.5,
        resync_settle_s=0.05,
        resync_timeout_s=0.5,
    )
    dev = cls("dev", transport=wire)
    await dev.connect()
    with pytest.raises(CommandTimeoutError):
        await dev.read("output_voltage_v")
    stop = asyncio.create_task(dev.stop())
    write = wire._write

    async def hurry_after_outp_off(data: bytes) -> None:
        await write(data)
        if data.startswith(b"OUTP OFF"):
            asyncio.get_running_loop().call_soon(stop.cancel)  # while it waits before OUTP:STAT?

    vars(wire)["_write"] = hurry_after_outp_off
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert wire.wire[-2:] == ["OUTP OFF", "OUTP:STAT?"], wire.wire
    assert await dev.read("output_voltage_v") == 12.5  # not 1.0, the answer to OUTP:STAT?


async def test_v2_a_second_reply_owed_makes_nothing_a_resynchronisation_dropped_count() -> None:
    """Two replies are owed (a stop query was written while the reply to an interrupted query was
    still owed): which line answers which cannot be told, so a line of the right shape that a
    resynchronisation drops cuts the wait for neither of them."""
    dev, wire, _ = namur(timeout_s=1.0)
    await dev.connect()
    shape = dev._lm().properties["temperature_c"].parse
    dev._lm_owe(wire, 1.0, (shape,))  # an interrupted read of temperature_c...
    dev._lm_owe(wire, 1.0, (shape,))  # ...and a second request, written without waiting for it
    wire._stale = True
    wire.cue(SOON, b"23.5 2\r\n")  # one of the two answers: dropped by the resynchronisation
    await wire.send("STOP_1")
    assert wire.dropped_in_resync(wire.resync_mark() - 1) == b"23.5 2\r\n"
    limits = waits(wire)
    await dev._lm_settle(wire)
    assert limits[:1] == [1.0], limits  # the whole time the replies were given, not the settle time


@HOW
@pytest.mark.parametrize("interrupted", ["answered-during-the-resynchronisation", "never-answered"])
async def test_v2_scpi_a_stop_whose_error_queue_cannot_be_read_is_not_confirmed(
    interrupted: str, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop's own SYST:ERR? is never answered: whatever became of the interrupted one, the stop
    is not confirmed.  When the interrupted answer came during the resynchronisation, the stop asks
    (and gets no answer); when it never came, the stop is still waiting for it and never asks."""
    monkeypatch.setattr("labmux.declarative._STOP_DRAIN_S", 0.6)
    answered = interrupted == "answered-during-the-resynchronisation"
    first = [(LATE, ERR_OK)] if answered else []
    outcome, _, wire = await scpi_stop_on_a_pending_query({"SYST:ERR?": [first, []]}, how)
    assert outcome["outcome"] == "failed", outcome
    assert "could not be read within 0.6 s after the stop steps" in outcome["error"], outcome
    assert ("SYST:ERR?" in wire[wire.index("OUTP OFF") :]) == answered, wire


def waits(wire: Wire) -> list[float]:
    """Record the time limit of every read of one byte from ``wire`` that waits (as _lm_settle does)."""
    limits: list[float] = []
    read_exactly = wire.read_exactly

    async def spy(count: int, *, timeout_s: float | None = None) -> bytes:
        if timeout_s:
            limits.append(timeout_s)
        return await read_exactly(count, timeout_s=timeout_s)

    vars(wire)["read_exactly"] = spy
    return limits


@pytest.mark.parametrize("stray", [False, True], ids=["answer-first", "other-line-first"])
async def test_v2_a_read_after_a_timed_out_read_waits_for_the_late_answer_not_for_any_line(
    stray: bool,
) -> None:
    """IN_PV_2 is answered only after its read gave up (1 s): at the next read's wait for silence.

    Once the late answer has come the wait is cut to the settle time, as before.  A line of another
    shape first cuts nothing: the answer is still to come.
    """
    dev, wire, _ = namur(
        {"IN_PV_2": [[(LATE, b"STATUS OK\r\n")] * stray + [(LATE, b"99.0 2\r\n")], [(SOON, b"23.5 2\r\n")]]}
    )
    wire.timeout_s = 1.0
    await dev.connect()
    with pytest.raises(CommandTimeoutError):
        await dev.read("temperature_c")
    limits = waits(wire)
    assert await dev.read("temperature_c") == 23.5  # its own answer, not the late one
    assert limits == [1.0] * (1 + stray) + [0.03], limits


async def test_v2_a_read_after_a_stop_whose_resynchronisation_dropped_the_late_answer_does_not_wait_for_it() -> (
    None
):
    """set_temperature's read-back (IN_SP_1) is cancelled; its answer comes, and is dropped, while the
    transport resynchronises before STOP_1.  The next read does not wait 1 s for it again."""
    dev, wire, _ = namur({"IN_SP_1": [[(LATE, b"60.0 1\r\n")], [(SOON, b"60.0 1\r\n")]]}, timeout_s=1.0)
    vars(dev)["_sleep"] = lambda seconds: asyncio.sleep(0)
    await dev.connect()
    job = asyncio.create_task(dev.invoke("set_temperature", {"temperature_c": 60}))
    async with asyncio.timeout(10):
        while "IN_SP_1" not in wire.wire:
            await asyncio.sleep(0.005)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert wire.wire[-2:] == ["STOP_1", "STOP_4"] and dev.last_error is None, dev.last_error
    limits = waits(wire)
    assert await dev.read("temperature_c") == 23.5
    assert limits[:1] == [0.03], limits  # the settle time, not the 1 s the answer was given


def test_v2_state_that_only_another_command_returns_is_not_sent() -> None:
    """The result of another command reaches no instrument: the limit would still be ignored."""
    text = SUPPLY + textwrap.dedent(
        """
        extensions:
          commands:
            show_limit:
              description: Show the limit.
              risk: low
              send: "PING"
              result: {limit_a: {value: lim, type: number, unit: A, description: The limit.}}
        """
    )
    message = problems(text)
    assert "'current_limit_a' is never sent" in message


@pytest.mark.parametrize(("sends", "loads"), [(10, True), (11, False)])
def test_v2_the_stop_budget_counts_the_quiet_before_each_next_message(sends: int, loads: bool) -> None:
    """Each send: listens (0.2 s), and the line must be quiet again before the next message (0.2 s)."""
    stop = "stop:\n" + "".join(f'  - {{send: "HALT{i}"}}\n' for i in range(sends))
    text = BATH.replace(STOP, stop)
    if loads:
        assert define(text)
    else:
        assert "more than the 4 s a stop may take" in problems(text)


async def test_v2_line_noise_before_a_query_is_dropped_but_a_line_that_never_ends_is_not_an_answer() -> None:
    """Undecodable noise that ends is dropped like any line nobody asked for; a fragment that never
    ends (a prompt without a line end) fails the request instead of being taken for silence."""
    dev, wire, _ = namur()
    await dev.connect()
    wire.inject(b"\xff\xfe\r\n")
    assert await dev.read("temperature_c") == 23.5
    wire.inject(b">")
    with pytest.raises(CommunicationError, match="did not end"):
        await dev.read("temperature_c")
