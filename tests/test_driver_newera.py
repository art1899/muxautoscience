"""Tests of the New Era NE-1000 driver against byte scripts from the findings and against its emulator.

Two kinds of far end are used:

* :class:`Script` - a fixed list of (request, reply) byte pairs.  The bytes are
  copied from the research findings F24-F28 (themselves taken from the
  manual, sec. 10, and from third-party logs) and written out literally here,
  never produced by the driver's or the emulator's formatting code.  These are
  the tests a serial log from a real pump can be compared with.
* :class:`Ne1000Emulator` - the behavioural model, for everything that needs
  time, state or fault injection.

A test that only compares the driver with the emulator says nothing about the
pump: both were written from the same manual.  Wherever a test guards against
a mistake in reading that manual, it therefore uses a :class:`Script` whose
bytes are quoted from the manual's grammar and tables, and says which section.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from conftest import Approver
from labmux import CallContext, Lab
from labmux.config import build_lab
from labmux.drivers.newera import Ne1000Emulator, Ne1000SyringePump
from labmux.errors import (
    CommandStoppedError,
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceError,
    InterlockError,
    InvalidParametersError,
    OutcomeUnknownError,
)
from labmux.jobs import JobState
from labmux.model import DeviceState, Maturity
from labmux.testing import check_driver
from labmux.transports.emulated import EmulatedTransport, Emulator

pytestmark = pytest.mark.anyio

# A B-D 60 mL syringe: 26.59 mm inside diameter (manual sec. 12.7).
OPTIONS: dict[str, Any] = {
    "syringe_diameter_mm": 26.59,
    "syringe_volume_ml": 60.0,
    "time_scale": 1000.0,
    "reply_timeout_s": 0.1,
}


class Script(Emulator):
    """A pump that answers from a fixed list of (request, reply) pairs, in order.

    A request that is not the next one in the list gets no reply (the driver
    sees a timeout) and is kept in ``unexpected``.
    """

    def __init__(self, exchanges: list[tuple[bytes, bytes]]) -> None:
        self.exchanges = list(exchanges)
        self.unexpected: list[bytes] = []
        self._pending = b""

    def receive(self, data: bytes) -> bytes:
        self._pending += data
        out = b""
        while b"\r" in self._pending:
            line, self._pending = self._pending.split(b"\r", 1)
            request = line + b"\r"
            if self.exchanges and self.exchanges[0][0] == request:
                out += self.exchanges.pop(0)[1]
            else:
                self.unexpected.append(request)
        return out


def pump(far_end: Emulator, **options: Any) -> Ne1000SyringePump:
    return Ne1000SyringePump("pump_1", transport=EmulatedTransport(far_end), options={**OPTIONS, **options})


async def connected(**options: Any) -> tuple[Ne1000SyringePump, Ne1000Emulator]:
    emulator_args = options.pop("emulator", {})
    emulator = Ne1000Emulator(time_scale=1000.0, **emulator_args)
    device = pump(emulator, **options)
    await device.connect()
    return device, emulator


def sent_since(emulator: Ne1000Emulator, mark: int) -> list[bytes]:
    return emulator.received[mark:]


# The connect sequence for the B-D 60 mL syringe, with the diameter already right.
# 00A?R, 00S and 00SNE1000V3.923 are F27's; the rest follow F27's grammar examples.
# VOL comes after the program: it is "applicable only with Rate Data Functions" (manual
# sec. 10.4.1), so it can be asked only once phase 1 is known to be a rate phase.  DIS comes
# last (F27's format): the counters against which the first stroke checks that the plunger
# has not been moved at the keypad since (manual sec. 6.9 and 7.6).
CONNECT = [
    (b"0\r", b"\x0200A?R\x03"),
    (b"0\r", b"\x0200S\x03"),
    (b"0VER\r", b"\x0200SNE1000V3.923\x03"),
    (b"0DIA\r", b"\x0200S26.59\x03"),
    (b"0PHN2\r", b"\x0200S\x03"),
    (b"0FUNSTP\r", b"\x0200S\x03"),
    (b"0PHN1\r", b"\x0200S\x03"),
    (b"0FUNRAT\r", b"\x0200S\x03"),
    (b"0VOL\r", b"\x0200S5.000ML\x03"),
    (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03"),
]

# The start of every stroke: the pump is stopped, it still holds the diameter of the
# configuration (F27: 0DIA -> 00S26.59; the keypad can change it, manual sec. 7.1), its counters
# are read (F27's DIS format, with the 0.000 of the captured 10SI0.000W20.00ML), and phase 1 is
# the selected phase.  The reply to the PHN query is <phase data>, which is <n>[<n>] (manual
# sec. 10.2.1 and 10.4.1).
READY = [
    (b"0\r", b"\x0200S\x03"),
    (b"0DIA\r", b"\x0200S26.59\x03"),
    (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03"),
    (b"0PHN\r", b"\x0200S01\x03"),
]

# The last exchange before RUN: the counter of the stroke reads zero, the pump is still stopped.
CLEARED = (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03")

# infuse(1.0 mL at 1.0 mL/min) up to RUN, on a pump whose phase 1 holds another stroke (F27's
# read-backs 00S20.00MM and 00S5.000ML).  The driver asks first and sends what differs: "do not
# re-send unchanged settings in loops because every set is written to non-volatile memory" (F28).
# 1 mL/min is sent as 60.00 mL/hr (F27's number format).
INFUSE_1_ML = [
    *READY,
    (b"0CLDINF\r", b"\x0200S\x03"),
    (b"0RAT\r", b"\x0200S20.00MM\x03"),
    (b"0VOL\r", b"\x0200S5.000ML\x03"),
    (b"0DIR\r", b"\x0200SWDR\x03"),
    (b"0DIRINF\r", b"\x0200S\x03"),
    (b"0RAT60.00MH\r", b"\x0200S\x03"),
    (b"0VOL1.000\r", b"\x0200S\x03"),
    (b"0RAT\r", b"\x0200S60.00MH\x03"),
    (b"0VOL\r", b"\x0200S1.000ML\x03"),
    (b"0DIR\r", b"\x0200SINF\x03"),
    CLEARED,
]

# The same stroke once more, from the clearing of the counter: phase 1 holds it, nothing is set.
SAME_AGAIN = [
    (b"0CLDINF\r", b"\x0200S\x03"),
    (b"0RAT\r", b"\x0200S60.00MH\x03"),
    (b"0VOL\r", b"\x0200S1.000ML\x03"),
    (b"0DIR\r", b"\x0200SINF\x03"),
    CLEARED,
]


async def scripted(exchanges: list[tuple[bytes, bytes]], **options: Any) -> tuple[Ne1000SyringePump, Script]:
    """A connected driver whose far end answers ``CONNECT`` and then ``exchanges``."""
    script = Script([*CONNECT, *exchanges])
    device = pump(script, **options)
    await device.connect()
    return device, script


def all_used(script: Script) -> bool:
    """Every scripted exchange took place, in order, and nothing else was sent."""
    return script.exchanges == [] and script.unexpected == []


# ---------------------------------------------------------------------------
# conformance and declaration


async def test_conformance() -> None:
    report = await check_driver(
        Ne1000SyringePump,
        options=OPTIONS,
        exercise={
            "declare_syringe_contents": {"contents_ml": 10.0},
            "withdraw": {"volume_ml": 1.0, "flow_rate_ml_min": 10.0},
            "infuse": {"volume_ml": 0.5, "flow_rate_ml_min": 10.0},
        },
    )
    assert report.ok, report.summary()
    assert not report.warnings, report.summary()
    assert not report.not_exercised


def test_declared_as_experimental_with_line_settings() -> None:
    assert Ne1000SyringePump.maturity is Maturity.EXPERIMENTAL
    assert "EXPERIMENTAL" in (Ne1000SyringePump.__doc__ or "").split("\n\n")[0]
    defaults = Ne1000SyringePump.transport_defaults
    assert (defaults["baudrate"], defaults["bytesize"], defaults["parity"], defaults["stopbits"]) == (
        19200,
        8,
        "N",
        1,
    )
    assert (
        "home_syringe"
        not in Ne1000SyringePump("p", transport=EmulatedTransport(Script([])), options=OPTIONS).commands
    )


def documented_configuration(**transport: Any) -> dict[str, Any]:
    """The configuration of docs/drivers/newera-ne1000.md: the transport has a type and a port."""
    return {
        "lab": {"name": "bench"},
        "devices": {
            "pump_1": {
                "driver": "newera.ne1000",
                "transport": {"type": "serial", "port": "/dev/ttyUSB0", **transport},
                "options": {"syringe_diameter_mm": 26.59, "syringe_volume_ml": 60, "initial_contents_ml": 0},
            }
        },
    }


def test_documented_configuration_needs_only_type_and_port() -> None:
    """Manual sec. 10.2: 8 data bits, no parity, 1 stop bit; requests end with CR, replies with ETX.

    The driver declares the line settings, the lab applies them to the
    device's transport section, and what the site writes there wins (many
    pumps run at 9600 baud, F24).  Nothing is opened here.
    """
    line: Any = build_lab(documented_configuration()).devices["pump_1"].transport
    assert (line.baudrate, line.bytesize, line.parity, line.stopbits) == (19200, 8, "N", 1)
    assert (line.xonxoff, line.rtscts) == (False, False)
    assert (line.write_termination, line.read_termination, line.timeout_s) == ("\r", "\x03", 1.0)
    slower: Any = build_lab(documented_configuration(baudrate=9600)).devices["pump_1"].transport
    assert (slower.baudrate, slower.read_termination) == (9600, "\x03")


async def test_documented_configuration_runs_in_simulation_at_the_labs_time_scale() -> None:
    lab = build_lab({**documented_configuration(), "simulation": {"time_scale": 1000}}, simulate=True)
    device = lab.devices["pump_1"]
    assert isinstance(device, Ne1000SyringePump)
    assert device.simulated
    assert device.options.time_scale == 1000
    await device.connect()
    try:
        started = time.monotonic()
        # 60 s of pump time
        result = await device.invoke("withdraw", {"volume_ml": 10.0, "flow_rate_ml_min": 10.0})
        assert time.monotonic() - started < 5.0
    finally:
        await device.disconnect()
    assert result == {"syringe_contents_ml": 10.0, "delivered_ml": 10.0}


def test_no_text_parameter_reaches_the_wire() -> None:
    device = pump(Script([]))
    for spec in device.commands.values():
        for name, schema in spec.params.get("properties", {}).items():
            assert schema.get("type") == "number", f"{spec.name}.{name}"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"syringe_diameter_mm": 26.555}, "4 digits"),
        ({"syringe_diameter_mm": 51.0}, "syringe_diameter_mm"),
        ({"initial_contents_ml": 61.0}, "initial_contents_ml"),
        ({"address": 100}, "address"),
        ({"poll_interval_s": 0.05}, "poll_interval_s"),
    ],
)
def test_bad_options_are_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        pump(Script([]), **change)


def test_limits_follow_the_syringe() -> None:
    device = pump(Script([]))
    flow = device.commands["infuse"].params["properties"]["flow_rate_ml_min"]
    volume = device.commands["withdraw"].params["properties"]["volume_ml"]
    # Manual sec. 12.7, B-D 60 mL: 28.32 mL/min at most, 23.35 uL/hr at least.
    assert flow["maximum"] == pytest.approx(28.32, rel=1e-3)
    assert flow["minimum"] * 60 * 1000 == pytest.approx(23.35, rel=1e-3)
    assert volume["maximum"] == 60.0
    with pytest.raises(InvalidParametersError):
        device.resolve("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 30.0})
    with pytest.raises(InvalidParametersError):
        device.resolve("withdraw", {"volume_ml": 61.0, "flow_rate_ml_min": 1.0})


# ---------------------------------------------------------------------------
# exact bytes (F27)


async def test_connect_sends_the_documented_bytes() -> None:
    script = Script(
        [
            *CONNECT[:3],
            # Diameter differs: set it (F27: 0DIA26.59 -> 00S), read it back (F27: 0DIA -> 00S26.59).
            (b"0DIA\r", b"\x0200S14.43\x03"),
            (b"0DIA26.59\r", b"\x0200S\x03"),
            (b"0DIA\r", b"\x0200S26.59\x03"),
            *CONNECT[4:],
        ]
    )
    device = pump(script)
    await device.connect()
    assert script.unexpected == []
    assert script.exchanges == []
    assert device.identity == {"model": "NE1000", "firmware": "3.923"}


async def test_infuse_sends_the_documented_bytes() -> None:
    script = Script(
        [
            *CONNECT,
            (b"0\r", b"\x0200S\x03"),
            (b"0DIA\r", b"\x0200S26.59\x03"),  # F27; sec. 7.1: the keypad can change the diameter
            (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03"),  # the counters: has the plunger moved since?
            (b"0PHN\r", b"\x0200S01\x03"),  # sec. 10.4.1: RAT, VOL and DIR go to the selected phase
            (b"0CLDINF\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S600.0MH\x03"),  # what phase 1 holds: asked before anything is set (F28)
            (b"0VOL\r", b"\x0200S12.50ML\x03"),
            (b"0DIR\r", b"\x0200SWDR\x03"),
            (b"0DIRINF\r", b"\x0200S\x03"),  # F27
            (b"0RAT20.00MM\r", b"\x0200S\x03"),  # F27
            (b"0VOL5.000\r", b"\x0200S\x03"),  # F27
            (b"0RAT\r", b"\x0200S20.00MM\x03"),  # F27
            (b"0VOL\r", b"\x0200S5.000ML\x03"),
            (b"0DIR\r", b"\x0200SINF\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03"),  # cleared, and the pump is still stopped
            (b"0RUN\r", b"\x0200I\x03"),  # F27
            (b"0\r", b"\x0200I\x03"),  # F27: 00I while pumping
            (b"0DIS\r", b"\x0200II2.500W0.000ML\x03"),
            (b"0\r", b"\x0200S\x03"),  # F27: 00S once the volume has been delivered
            (b"0DIS\r", b"\x0200SI5.000W0.000ML\x03"),  # F27
        ]
    )
    device = pump(script, initial_contents_ml=5.0)
    await device.connect()
    result = await device.invoke("infuse", {"volume_ml": 5.0, "flow_rate_ml_min": 20.0})
    assert script.unexpected == []
    assert script.exchanges == []
    assert result == {"syringe_contents_ml": 0.0, "delivered_ml": 5.0}


async def test_stop_while_pumping_sends_the_documented_bytes() -> None:
    script = Script([*CONNECT, (b"0STP\r", b"\x0200P\x03")])  # F27
    device = pump(script)
    await device.connect()
    await device.stop()
    assert script.unexpected == []
    assert script.exchanges == []


async def test_withdraw_at_address_10_reads_the_captured_counter() -> None:
    """F27's third-party capture from a pump at address 10: 10SI0.000W20.00ML."""
    at_10 = [(b"1" + request, b"\x0210" + reply[3:]) for request, reply in CONNECT]
    script = Script(
        [
            *at_10,
            (b"10\r", b"\x0210S\x03"),
            (b"10DIA\r", b"\x0210S26.59\x03"),
            (b"10DIS\r", b"\x0210SI0.000W0.000ML\x03"),
            (b"10PHN\r", b"\x0210S01\x03"),
            (b"10CLDWDR\r", b"\x0210S\x03"),
            (b"10RAT\r", b"\x0210S20.00MM\x03"),  # the rate is the one wanted: it is not sent again
            (b"10VOL\r", b"\x0210S5.000ML\x03"),
            (b"10DIR\r", b"\x0210SINF\x03"),
            (b"10DIRWDR\r", b"\x0210S\x03"),
            (b"10VOL20.00\r", b"\x0210S\x03"),
            (b"10RAT\r", b"\x0210S20.00MM\x03"),
            (b"10VOL\r", b"\x0210S20.00ML\x03"),
            (b"10DIR\r", b"\x0210SWDR\x03"),
            (b"10DIS\r", b"\x0210SI0.000W0.000ML\x03"),
            (b"10RUN\r", b"\x0210W\x03"),
            (b"10\r", b"\x0210S\x03"),
            (b"10DIS\r", b"\x0210SI0.000W20.00ML\x03"),
        ]
    )
    device = pump(script, address=10, initial_contents_ml=0.0)
    await device.connect()
    result = await device.invoke("withdraw", {"volume_ml": 20.0, "flow_rate_ml_min": 20.0})
    assert script.unexpected == []
    assert script.exchanges == []
    assert result == {"syringe_contents_ml": 20.0, "delivered_ml": 20.0}


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (b"\x0200S?OOR\x03", "?OOR"),  # F27: 0RAT9999MM -> 00S?OOR
        (b"\x0200S?\x03", "?"),  # F27: 0XYZ -> 00S?
    ],
)
async def test_documented_error_replies(reply: bytes, code: str) -> None:
    script = Script([*CONNECT, *READY, (b"0CLDINF\r", reply)])
    device = pump(script, initial_contents_ml=5.0)
    await device.connect()
    with pytest.raises(DeviceError) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert caught.value.device_code == code
    assert caught.value.hint
    assert await device.read("syringe_contents_ml") == 5.0  # nothing moved


@pytest.mark.parametrize(
    ("flow", "volume", "rate_bytes", "volume_bytes"),
    [
        (20.0, 5.0, b"0RAT20.00MM\r", b"0VOL5.000\r"),
        (10.0, 12.5, b"0RAT600.0MH\r", b"0VOL12.50\r"),
        (0.5, 0.25, b"0RAT500.0UM\r", b"0VOL0.250\r"),
        (0.001, 0.001, b"0RAT60.00UH\r", b"0VOL0.001\r"),
        (28.3, 60.0, b"0RAT28.30MM\r", b"0VOL60.00\r"),
    ],
)
async def test_units_are_chosen_so_numbers_stay_below_1000(
    flow: float, volume: float, rate_bytes: bytes, volume_bytes: bytes
) -> None:
    device, emulator = await connected(initial_contents_ml=0.0)
    mark = len(emulator.received)
    await device.invoke("withdraw", {"volume_ml": volume, "flow_rate_ml_min": flow})
    sent = sent_since(emulator, mark)
    assert sent[:5] == [b"0\r", b"0DIA\r", b"0DIS\r", b"0PHN\r", b"0CLDWDR\r"]
    assert sent[5:8] == [b"0RAT\r", b"0VOL\r", b"0DIR\r"]  # asked first: the phase holds nothing yet
    assert sent[8:11] == [b"0DIRWDR\r", rate_bytes, volume_bytes]


async def test_small_syringe_uses_microlitres() -> None:
    # SGE 0.5 mL gas-tight syringe, 3.257 mm (manual sec. 12.7).
    device, emulator = await connected(syringe_diameter_mm=3.257, syringe_volume_ml=0.5)
    assert emulator.volume_units == "UL"
    mark = len(emulator.received)
    await device.invoke("withdraw", {"volume_ml": 0.25, "flow_rate_ml_min": 0.1})
    assert b"0VOL250.0\r" in sent_since(emulator, mark)
    assert b"0RAT100.0UM\r" in sent_since(emulator, mark)


async def test_volume_that_would_be_rounded_is_refused_before_anything_is_sent() -> None:
    device, emulator = await connected()
    mark = len(emulator.received)
    with pytest.raises(InvalidParametersError, match="rounding"):
        await device.precheck("infuse", {"volume_ml": 0.0004, "flow_rate_ml_min": 1.0})
    assert sent_since(emulator, mark) == []


# ---------------------------------------------------------------------------
# through a lab


def lab_with(device: Ne1000SyringePump) -> Lab:
    lab = Lab("test lab")
    lab.add_device(device)
    return lab


async def test_strokes_through_a_lab_need_approval_and_are_audited() -> None:
    emulator = Ne1000Emulator(time_scale=1000.0)
    device = pump(emulator, initial_contents_ml=0.0)
    approver = Approver(True)
    ctx = CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")
    async with lab_with(device) as lab:
        job = await lab.execute("pump_1", "withdraw", {"volume_ml": 5.0, "flow_rate_ml_min": 20.0}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED, job.error
        assert job.result == {"syringe_contents_ml": 5.0, "delivered_ml": 5.0}
        assert job.progress == 1.0
        job = await lab.execute("pump_1", "infuse", {"volume_ml": 2.0, "flow_rate_ml_min": 10.0}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED, job.error
        assert (await lab.read("pump_1", ["syringe_contents_ml"]))["syringe_contents_ml"]["value"] == 3.0
        events = [record["event"] for record in lab.audit.recent(100)]
    assert len(approver.requests) == 2
    assert events.count("command.succeeded") == 2


async def test_declaring_contents_needs_approval() -> None:
    device = pump(Ne1000Emulator(time_scale=1000.0))
    approver = Approver(False)
    ctx = CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")
    async with lab_with(device) as lab:
        job = await lab.execute("pump_1", "declare_syringe_contents", {"contents_ml": 30.0}, ctx=ctx)
        assert job.state is JobState.DENIED
        assert len(approver.requests) == 1
        assert await device.read("syringe_contents_ml") is None
        # A "no" stands for a while for the session that got it (the lab's cool-down after a
        # declined request), so the declaration that is approved comes from another session.
        agreeing = Approver(True)
        other = CallContext(actor="kim", source="test", approver=agreeing, approver_trust="operator")
        job = await lab.execute("pump_1", "declare_syringe_contents", {"contents_ml": 25.0}, ctx=other)
        assert job.state is JobState.SUCCEEDED, job.error
        assert len(agreeing.requests) == 1
        assert await device.read("syringe_contents_ml") == 25.0
    with pytest.raises(InvalidParametersError):
        device.resolve("declare_syringe_contents", {"contents_ml": 61.0})


async def test_strokes_that_do_not_fit_are_refused_before_approval() -> None:
    emulator = Ne1000Emulator(time_scale=1000.0)
    device = pump(emulator, initial_contents_ml=55.0)
    approver = Approver(True)
    ctx = CallContext(actor="pat", source="test", approver=approver, approver_trust="operator")
    async with lab_with(device) as lab:
        mark = len(emulator.received)
        with pytest.raises(InterlockError, match="5 mL free"):
            await lab.submit("pump_1", "withdraw", {"volume_ml": 6.0, "flow_rate_ml_min": 1.0}, ctx=ctx)
        with pytest.raises(InterlockError, match="holds 55 mL"):
            await lab.submit("pump_1", "infuse", {"volume_ml": 56.0, "flow_rate_ml_min": 1.0}, ctx=ctx)
        assert approver.requests == []
        assert sent_since(emulator, mark) == []


async def test_stroke_that_does_not_fit_is_refused_by_the_command_itself() -> None:
    """The capability: "Refused when the volume does not fit into what is free."

    The lab runs precheck before a command; ``Device.invoke`` - a script that
    uses the driver without a lab - does not, and must get the same refusal.
    """
    device, emulator = await connected(initial_contents_ml=55.0)
    mark = len(emulator.received)
    with pytest.raises(InterlockError, match="5 mL free"):
        await device.invoke("withdraw", {"volume_ml": 6.0, "flow_rate_ml_min": 1.0})
    with pytest.raises(InterlockError, match="holds 55 mL"):
        await device.invoke("infuse", {"volume_ml": 56.0, "flow_rate_ml_min": 1.0})
    assert sent_since(emulator, mark) == []
    assert await device.read("syringe_contents_ml") == 55.0


async def test_unknown_level_is_checked_against_capacity_only() -> None:
    device, _ = await connected()
    assert await device.read("syringe_contents_ml") is None
    await device.precheck("infuse", {"volume_ml": 60.0, "flow_rate_ml_min": 1.0})
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result["syringe_contents_ml"] is None


async def test_reconnect_forgets_the_level() -> None:
    device, _ = await connected(initial_contents_ml=10.0)
    assert await device.read("syringe_contents_ml") == 10.0
    await device.disconnect()
    await device.connect()
    assert await device.read("syringe_contents_ml") is None


async def test_configured_level_survives_a_connect_that_got_no_answer() -> None:
    """The pump was switched off when labmux started: nothing speaks against the configured level.

    Without it the driver would check strokes against the capacity of the
    syringe only - an infuse from the empty syringe would not be refused.
    """
    script = Script([])
    device = pump(script, initial_contents_ml=0.0)
    with pytest.raises(CommandTimeoutError):
        await device.connect()
    assert script.unexpected == [b"0\r"]
    script.exchanges, script.unexpected = list(CONNECT), []  # someone switches the pump on
    await device.connect()
    assert await device.read("syringe_contents_ml") == 0.0
    with pytest.raises(InterlockError, match="cannot infuse 5 mL: the syringe holds 0 mL"):
        await device.invoke("infuse", {"volume_ml": 5.0, "flow_rate_ml_min": 5.0})
    assert all_used(script)
    await device.disconnect()
    script.exchanges = list(CONNECT)
    await device.connect()  # a reconnect after a connect that succeeded: unknown, as before
    assert await device.read("syringe_contents_ml") is None


@pytest.mark.parametrize(
    "first_attempt",
    [
        [(b"0\r", b"\x0200I\x03")],  # sec. 10.3: infusing - someone runs the pump from its keypad
        [(b"0\r", b"\x0200A?S\x03")],  # sec. 10.3: the stall alarm, from before labmux came
        [(b"0\r", b"\x0200A?R\x03"), (b"0\r", b"\x0200S\x03"), (b"0VER\r", b"\x0200A?S\x03")],
    ],
)
async def test_configured_level_is_dropped_when_a_failed_connect_found_the_pump_running_or_in_alarm(
    first_attempt: list[tuple[bytes, bytes]],
) -> None:
    script = Script(first_attempt)
    device = pump(script, initial_contents_ml=30.0)
    with pytest.raises(DeviceError):
        await device.connect()
    assert all_used(script)
    script.exchanges = list(CONNECT)
    await device.connect()
    assert await device.read("syringe_contents_ml") is None


# ---------------------------------------------------------------------------
# alarms, errors and replies that do not belong


@pytest.mark.parametrize("alarm", ["R", "S", "T", "E", "O"])
async def test_every_alarm_is_a_device_error_and_forgets_the_level(alarm: str) -> None:
    device, emulator = await connected(initial_contents_ml=10.0)
    emulator.raise_alarm(alarm, on_command="")
    mark = len(emulator.received)
    with pytest.raises(DeviceError) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert caught.value.device_code == f"A?{alarm}"
    assert caught.value.hint
    assert await device.read("syringe_contents_ml") is None
    assert b"0RUN\r" not in sent_since(emulator, mark)


@pytest.mark.parametrize("error", ["?", "?NA", "?OOR", "?COM", "?IGN"])
async def test_every_error_reply_is_a_device_error(error: str) -> None:
    device, emulator = await connected(initial_contents_ml=10.0)
    mark = len(emulator.received)
    original_receive = emulator.receive

    def corrupt_rate(data: bytes) -> bytes:
        if data.startswith(b"0RAT") and data != b"0RAT\r":
            emulator.replace_next_reply(b"\x0200S" + error.encode() + b"\x03")
        return original_receive(data)

    emulator.receive = corrupt_rate  # type: ignore[method-assign]
    with pytest.raises(DeviceError) as caught:
        await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert caught.value.device_code == error
    assert caught.value.hint
    assert b"0RUN\r" not in sent_since(emulator, mark)
    assert await device.read("syringe_contents_ml") == 10.0


@pytest.mark.parametrize(
    ("reply", "error", "match"),
    [
        (b"garbage\x03", CommunicationError, "does not start with STX"),
        (b"\x0200Q\x03", CommunicationError, "cannot read"),
        (b"\x02\x03", CommunicationError, "cannot read"),
        (b"\x0200S\xff\x03", CommunicationError, "cannot read"),
        (b"\x0200S?XYZ\x03", CommunicationError, "unknown error"),
        (b"\x0201S\x03", CommunicationError, "address 1"),
        (b"\x0200SNE1000V3.923\x03", CommunicationError, "not a reply"),  # belongs to VER
        (b"\x0200S", CommandTimeoutError, "no reply"),  # cut short: no ETX
    ],
)
async def test_replies_that_do_not_belong_are_errors(
    reply: bytes, error: type[Exception], match: str
) -> None:
    device, emulator = await connected(initial_contents_ml=10.0)
    emulator.replace_next_reply(reply)  # the reply to the stroke's first status query
    mark = len(emulator.received)
    with pytest.raises(error, match=match) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert getattr(caught.value, "hint", None)
    assert sent_since(emulator, mark) == [b"0\r"]
    # The line recovers: the next stroke works.
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result["delivered_ml"] == 1.0


async def test_reply_for_another_command_at_read_back_stops_before_run() -> None:
    device, emulator = await connected(initial_contents_ml=10.0)
    original_receive = emulator.receive

    def swap(data: bytes) -> bytes:
        if data == b"0DIR\r":
            emulator.replace_next_reply(b"\x0200S5.000ML\x03")  # a VOL reply where DIR's is due
        return original_receive(data)

    emulator.receive = swap  # type: ignore[method-assign]
    mark = len(emulator.received)
    with pytest.raises(CommunicationError, match="not a reply"):
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert b"0RUN\r" not in sent_since(emulator, mark)


async def test_silent_pump_at_another_address_times_out_with_a_hint() -> None:
    emulator = Ne1000Emulator(address=3)
    device = pump(emulator)
    with pytest.raises(CommandTimeoutError) as caught:
        await device.connect()
    assert "address" in (caught.value.hint or "")
    assert device.state is DeviceState.ERROR


async def test_pump_left_in_safe_mode_is_recognised() -> None:
    device = pump(Ne1000Emulator(safe_mode=True))
    with pytest.raises(CommunicationError) as caught:
        await device.connect()
    assert "Safe mode" in (caught.value.hint or "")


async def test_non_reset_alarm_at_connect_is_reported() -> None:
    emulator = Ne1000Emulator()
    emulator.raise_alarm("S", on_command="VER")
    device = pump(emulator)
    with pytest.raises(DeviceError) as caught:
        await device.connect()
    assert caught.value.device_code == "A?S"


async def test_pump_running_from_its_keypad_is_not_taken_over() -> None:
    device, emulator = await connected()
    emulator.state = "I"
    mark = len(emulator.received)
    with pytest.raises(InterlockError, match="infusing"):
        await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert sent_since(emulator, mark) == [b"0\r"]


@pytest.mark.parametrize("while_paused", ["refused", "accepted"])
async def test_paused_program_is_reset_before_a_stroke(while_paused: str) -> None:
    """RUN would resume a paused program (sec. 7.7); STP while paused resets it.

    Whether a paused program is "operating", so that sets are refused, the
    manual does not say in one place.  The driver does not try: it cancels
    the pause first.
    """
    device, emulator = await connected(emulator={"settings_while_paused": while_paused})
    emulator.state = "P"
    either = b"\x0200P?NA\x03" if while_paused == "refused" else b"\x0200S\x03"
    assert emulator.receive(b"0CLDWDR\r") == either
    emulator.state = "P"
    mark = len(emulator.received)
    await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert sent_since(emulator, mark)[:6] == [
        b"0\r",
        b"0STP\r",
        b"0DIA\r",
        b"0DIS\r",
        b"0PHN\r",
        b"0CLDWDR\r",
    ]


# ---------------------------------------------------------------------------
# during a stroke


async def test_stall_mid_stroke_fails_the_job_with_what_was_delivered() -> None:
    emulator = Ne1000Emulator(time_scale=1000.0)
    device = pump(emulator, initial_contents_ml=0.0)
    ctx = CallContext(actor="pat", source="test", approver=Approver(True), approver_trust="operator")
    async with lab_with(device) as lab:
        emulator.stall_at_ml = 1.0
        job = await lab.execute("pump_1", "withdraw", {"volume_ml": 5.0, "flow_rate_ml_min": 20.0}, ctx=ctx)
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["details"]["device_code"] == "A?S"
        assert job.error["details"]["delivered_ml"] == pytest.approx(1.0, abs=0.001)
        assert job.error["details"]["requested_ml"] == 5.0
        assert job.error["details"]["pump_stopped"] is True
        assert await device.read("syringe_contents_ml") is None
    assert emulator.received.count(b"0RUN\r") == 1  # never retried
    assert emulator.state in ("S", "P")


async def test_pump_that_does_not_finish_is_stopped_at_the_deadline() -> None:
    device, emulator = await connected(initial_contents_ml=0.0, stroke_margin_s=0.05)
    original_receive = emulator.receive

    def turn_the_rate_down(data: bytes) -> bytes:
        reply = original_receive(data)
        if data == b"0RUN\r":
            emulator.rate = 0.06  # at the keypad, which the manual allows while pumping (sec. 7.5)
        return reply

    emulator.receive = turn_the_rate_down  # type: ignore[method-assign]
    with pytest.raises(CommandTimeoutError, match="did not finish") as caught:
        await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    # The error is raised before STP is sent: it must not claim what it cannot know yet.
    assert "was stopped" not in (caught.value.hint or "")
    assert caught.value.details["pump_stopped"] is True
    assert caught.value.retryable is False  # part of the stroke was pumped: not "the same again"
    assert emulator.state in ("S", "P")
    assert emulator.received[-2:] == [b"0STP\r", b"0DIS\r"]
    assert 0 < emulator.withdrawn_ml < 1.0
    assert await device.read("syringe_contents_ml") is None


async def test_pump_that_runs_on_after_its_volume_is_stopped_at_the_next_poll() -> None:
    """Sec. 12.4, "Pump doesn't stop after dispensing a set volume": phase 2 is no longer a stop."""
    device, emulator = await connected(initial_contents_ml=0.0, stroke_margin_s=5.0)
    emulator.functions[2] = "RAT"  # someone reprogrammed phase 2 at the keypad
    started = time.monotonic()
    with pytest.raises(DeviceError, match="has moved") as caught:
        await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 2.0})
    assert time.monotonic() - started < 2.0  # not at the deadline, which is 5 s away
    assert caught.value.details["pump_stopped"] is True
    assert caught.value.details["requested_ml"] == 1.0
    assert emulator.state in ("S", "P")
    assert emulator.received[-2:] == [b"0STP\r", b"0DIS\r"]
    assert await device.read("syringe_contents_ml") is None


async def test_keypad_stop_mid_stroke_is_an_error_not_a_success() -> None:
    device, emulator = await connected(initial_contents_ml=0.0)
    original_receive = emulator.receive

    def press_stop(data: bytes) -> bytes:
        if data == b"0DIS\r" and emulator.state == "W":
            emulator.state = "P"
        return original_receive(data)

    emulator.receive = press_stop  # type: ignore[method-assign]
    # 50 mL at 1 mL/min: 50 min of pump time, 3 s at time_scale 1000, so the stroke is still under way at the
    # driver's first poll however late that comes (a timer on Windows ends up to 16 ms late); the key
    # then ends it at once.
    # A stop ends the stroke without a result, and the stroke did not fail either (labmux.errors).
    with pytest.raises(CommandStoppedError, match="paused"):
        await device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 1.0})
    assert await device.read("syringe_contents_ml") is None


async def test_cancelling_a_stroke_through_the_lab_stops_the_pump() -> None:
    emulator = Ne1000Emulator(time_scale=1000.0)
    device = pump(emulator, initial_contents_ml=0.0)
    ctx = CallContext(actor="pat", source="test", approver=Approver(True), approver_trust="operator")
    async with lab_with(device) as lab:
        # 50 mL at 1 mL/min: 50 min of pump time, 3 s at time_scale 1000.
        job = await lab.submit("pump_1", "withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 1.0}, ctx=ctx)
        for _ in range(200):
            if job.progress:
                break
            await asyncio.sleep(0.005)
        await lab.cancel(job.id, ctx=ctx)
        assert job.state is JobState.CANCELLED
        assert job.device_stop is not None
        assert job.device_stop["outcome"] == "stopped"
        assert emulator.state in ("S", "P")
        contents = await device.read("syringe_contents_ml")
    assert b"0STP\r" in emulator.received
    assert contents == pytest.approx(emulator.withdrawn_ml, abs=0.002)
    assert 0 < contents < 50


async def test_cancellation_propagates_and_leaves_the_pump_stopped() -> None:
    device, emulator = await connected(initial_contents_ml=0.0)
    task = asyncio.ensure_future(device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 1.0}))
    while emulator.state != "W" and not task.done():
        await asyncio.sleep(0.002)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert emulator.state == "P"
    await device.stop()  # what the lab does next: idempotent
    assert emulator.state == "S"


# ---------------------------------------------------------------------------
# late replies


async def test_late_reply_that_arrives_before_the_next_exchange_is_discarded() -> None:
    device, emulator = await connected(initial_contents_ml=10.0)
    emulator.withhold_replies = 1
    with pytest.raises(CommandTimeoutError, match="status query"):
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    # The withheld reply turns up after the driver gave up waiting ...
    late = emulator.release_withheld()
    assert late == b"\x0200S\x03"
    assert isinstance(device.transport, EmulatedTransport)
    device.transport.inject(late)
    # ... and the next exchange drops it instead of reading it as its own.
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result == {"syringe_contents_ml": 9.0, "delivered_ml": 1.0}


async def test_late_reply_that_arrives_after_the_next_request_is_caught() -> None:
    """The worst case: the late reply comes in after the next request was sent.

    The emulator puts the withheld reply on the wire just before the reply to
    the next request, so the driver reads it as that request's reply.
    """
    device, emulator = await connected(initial_contents_ml=10.0)
    original_receive = emulator.receive

    def delay_read_back(data: bytes) -> bytes:
        if data == b"0RAT\r":
            emulator.withhold_replies = 1
        return original_receive(data)

    emulator.receive = delay_read_back  # type: ignore[method-assign]
    mark = len(emulator.received)
    with pytest.raises(CommandTimeoutError):
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    emulator.receive = original_receive  # type: ignore[method-assign]
    # The next stroke's status query receives b"\x0200S20.00MM\x03", RAT's late reply.
    with pytest.raises(CommunicationError, match="not a reply to the status query"):
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert b"0RUN\r" not in sent_since(emulator, mark)
    assert await device.read("syringe_contents_ml") == 10.0
    # The transport drops the reply left over, and the line is in step again.
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result == {"syringe_contents_ml": 9.0, "delivered_ml": 1.0}


# ---------------------------------------------------------------------------
# stop()


async def test_stop_confirms_by_status_and_is_idempotent() -> None:
    device, emulator = await connected()
    await device.stop()
    await device.stop()
    assert emulator.received[-2:] == [b"0STP\r", b"0STP\r"]


@pytest.mark.parametrize("alarm_blocks_command", [True, False])
async def test_stop_repeats_stp_after_an_alarm_reply(alarm_blocks_command: bool) -> None:
    """The alarm reply acknowledges the alarm; STP itself was not carried out (F24).

    That is the reading of other drivers, not a sentence of the manual: the
    second STP is right if the first one was carried out, too.
    """
    device, emulator = await connected(
        initial_contents_ml=5.0, emulator={"alarm_blocks_command": alarm_blocks_command}
    )
    emulator.state = "I"
    emulator.raise_alarm("S", on_command="STP")
    await device.stop()
    assert emulator.received[-2:] == [b"0STP\r", b"0STP\r"]
    assert emulator.sent[-2] == b"\x0200A?S\x03"
    assert emulator.state == ("P" if alarm_blocks_command else "S")
    assert await device.read("syringe_contents_ml") is None


async def test_stop_that_is_not_confirmed_raises() -> None:
    device, emulator = await connected()
    for _ in range(3):
        emulator.replace_next_reply(b"\x0200I?NA\x03")
    mark = len(emulator.received)
    with pytest.raises(DeviceError, match="infusing"):
        await device.stop()
    assert sent_since(emulator, mark) == [b"0STP\r"] * 3


async def test_stop_whose_reply_is_late_asks_again() -> None:
    device, emulator = await connected()
    emulator.state = "I"
    emulator.withhold_replies = 1
    await device.stop()
    assert emulator.received[-2:] == [b"0STP\r", b"0STP\r"]
    assert emulator.state == "S"


@pytest.mark.parametrize(
    "first_reply",
    [
        b"\x0200W\x03",  # the late reply of a status poll: the pump was busy and never saw STP
        b"\x0200I?IGN\x03",  # sec. 10.3: "Command ignored due to a simultaneous new Phase start"
        b"\x0200I?COM\x03",  # sec. 10.3: "Invalid communications packet received"
        b"\x0200S?COM\x03",
        b"\x0200A?S\x03",  # an alarm reply acknowledges the alarm; STP was not carried out
        b"\x0200S20.00MM\x03",  # the late reply of a RAT query
        b"\x0201P\x03",  # another pump's reply
        b"\xff\xfe\x03",
        b"",  # nothing within the time limit
    ],
)
async def test_stop_repeats_stp_until_a_reply_shows_the_pump_at_rest(first_reply: bytes) -> None:
    """Sec. 10.2: the pump "will not accept any further communications until the current command
    has been processed" - an STP that follows a request whose reply is late can be lost, and that
    late reply is then read where STP's reply is expected."""
    device, script = await scripted([(b"0STP\r", first_reply), (b"0STP\r", b"\x0200P\x03")])  # F27: 00P
    await device.stop()
    assert all_used(script)


async def test_stop_gives_up_after_three_replies_from_a_moving_pump() -> None:
    device, script = await scripted([(b"0STP\r", b"\x0200W\x03")] * 3)
    with pytest.raises(DeviceError, match="withdrawing") as caught:
        await device.stop()
    assert caught.value.hint
    assert all_used(script)


async def scripted_line(
    exchanges: list[tuple[bytes, bytes]], resync_settle_s: float, **options: Any
) -> tuple[Ne1000SyringePump, Script]:
    """As scripted(), on a transport that waits ``resync_settle_s`` for silence after a cut exchange."""
    script = Script([*CONNECT, *exchanges])
    transport = EmulatedTransport(script, resync_settle_s=resync_settle_s)
    device = Ne1000SyringePump("pump_1", transport=transport, options={**OPTIONS, **options})
    await device.connect()
    return device, script


async def test_stop_attempts_share_the_time_the_lab_gives_a_stop() -> None:
    """Three silent STPs of 2 s each would outlast a stop of 3 s: the second waits only for what
    is left, and stop() reports its own failure instead of being cancelled by the lab.

    The stop keeps a tenth of the lab's time in hand (0.3 s here), which has to be large against
    how late a busy computer wakes the event loop: the times are seconds, not tenths of one.
    """
    device, script = await scripted_line([(b"0STP\r", b"")] * 3, 0.1, reply_timeout_s=2.0)
    device.stop_timeout_s = 3.0
    started = time.monotonic()
    # The second STP waits about 2.7 - 2.0 - 0.1 = 0.6 s, not its 2 s; less if the first came back late.
    with pytest.raises(
        CommandTimeoutError, match=r"within 0\.[1-6]\d* s.*STP was sent 2 time\(s\)"
    ) as caught:
        await device.stop()
    assert time.monotonic() - started < device.stop_timeout_s
    assert "does not allow another attempt" in caught.value.message
    assert script.unexpected == [] and len(script.exchanges) == 1  # the third STP was not sent


async def test_stop_budget_counts_the_wait_for_silence_before_a_repeated_stp() -> None:
    """After an unanswered STP the transport waits resync_settle_s before it writes again; with
    0.9 s of the stop's time, 0.15 s spent and 1.5 s of waiting for silence to come, no second STP
    fits, so stop() says so at once rather than run past the lab's limit."""
    device, script = await scripted_line([(b"0STP\r", b"")] * 3, 1.5, reply_timeout_s=0.15)
    device.stop_timeout_s = 1.0
    started = time.monotonic()
    with pytest.raises(CommandTimeoutError, match=r"STP was sent 1 time\(s\)"):
        await device.stop()
    # A second STP would have come only after the 1.5 s of silence, past the lab's limit.
    assert time.monotonic() - started < device.stop_timeout_s
    assert script.unexpected == [] and len(script.exchanges) == 2  # only the first STP was sent


async def test_stroke_whose_stop_is_not_confirmed_is_an_unknown_outcome_without_a_lab() -> None:
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200P\x03"),
            (b"0DIS\r", b"\x0200PI0.250W0.000ML\x03"),
            *[(b"0STP\r", b"\x0200I\x03")] * 3,
        ],
        initial_contents_ml=5.0,
    )
    with pytest.raises(OutcomeUnknownError, match="did not confirm that it stopped") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert "may still be moving" in (caught.value.hint or "")
    assert caught.value.retryable is False
    assert caught.value.details["stroke_error"] == "stopped"
    assert all_used(script)


# ---------------------------------------------------------------------------
# the emulator's switches for what the research could not settle (F28)


@pytest.mark.parametrize("reply_when_stopped", ["status", "not_applicable"])
async def test_stp_when_already_stopped_either_reading(reply_when_stopped: str) -> None:
    device, emulator = await connected(emulator={"stop_when_stopped": reply_when_stopped})
    await device.stop()
    expected = b"\x0200S?NA\x03" if reply_when_stopped == "not_applicable" else b"\x0200S\x03"
    assert emulator.sent[-1] == expected


@pytest.mark.parametrize(("digits", "status_reply"), [(1, b"\x020S\x03"), (2, b"\x0200S\x03")])
async def test_one_or_two_digit_reply_address(digits: int, status_reply: bytes) -> None:
    device, emulator = await connected(initial_contents_ml=0.0, emulator={"address_digits": digits})
    result = await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result["delivered_ml"] == 1.0
    assert status_reply in emulator.sent


@pytest.mark.parametrize(("printed", "reply"), [("integer", b"1500UL"), ("trailing_point", b"1500.UL")])
async def test_values_of_1000_and_more_either_reading(printed: str, reply: bytes) -> None:
    emulator = Ne1000Emulator(large_numbers=printed)  # type: ignore[arg-type]
    emulator.diameter_mm, emulator.volume_units, emulator.target = 26.59, "UL", 1500.0
    device = pump(emulator)
    await device.connect()
    assert b"\x0200S" + reply + b"\x03" in emulator.sent
    assert b"0VOLML\r" in emulator.received


@pytest.mark.parametrize("with_data", [False, True])
async def test_alarm_reply_with_or_without_data(with_data: bool) -> None:
    device, emulator = await connected(initial_contents_ml=10.0, emulator={"alarm_data": with_data})
    emulator.raise_alarm("E", on_command="RAT")
    with pytest.raises(DeviceError) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert caught.value.device_code == "A?E"
    expected = b"\x0200A?E0.000MH\x03" if with_data else b"\x0200A?E\x03"
    assert emulator.sent[-1] == expected


@pytest.mark.parametrize("power_up_alarm", [False, True])
async def test_status_query_on_connect_with_or_without_reset_alarm(power_up_alarm: bool) -> None:
    _, emulator = await connected(emulator={"power_up_alarm": power_up_alarm})
    status_queries = 2 if power_up_alarm else 1
    assert emulator.received[: status_queries + 1] == [b"0\r"] * status_queries + [b"0VER\r"]


async def test_emulator_pumps_on_without_a_stop_phase() -> None:
    """Sec. 12.4: without a stop function in phase 2 the pump does not stop - why connect programs one."""
    emulator = Ne1000Emulator(time_scale=1000.0, power_up_alarm=False)
    for command in (b"0DIA26.59\r", b"0RAT20.00MM\r", b"0VOL0.100\r", b"0RUN\r"):
        assert emulator.receive(command) in (b"\x0200S\x03", b"\x0200W\x03", b"\x0200I\x03")
    await asyncio.sleep(0.05)
    assert emulator.receive(b"0\r") == b"\x0200I\x03"


# ---------------------------------------------------------------------------
# identity and connect on pumps that are not fresh from the box


@pytest.mark.parametrize(
    ("reply", "upgrade"),
    [(b"\x0200SNE1000XV3.923\x03", "X"), (b"\x0200SNE1000X2V3.923\x03", "X2")],
)
async def test_version_of_a_pump_with_a_firmware_upgrade(reply: bytes, upgrade: str) -> None:
    """Sec. 12.3.8 lists the upgrades FW-1X and FW-1X2; NESP-Lib, written against real pumps,
    parses the version as NE<n>[X[<n>]]V<n>.<n> (F26)."""
    script = Script([*CONNECT[:2], (b"0VER\r", reply), *CONNECT[3:]])
    device = pump(script)
    await device.connect()
    assert all_used(script)
    assert device.identity == {"model": "NE1000", "firmware": "3.923", "firmware_upgrade": upgrade}


async def test_connect_works_whatever_phase_the_pump_was_left_on() -> None:
    """Sec. 10.4.1: RAT and VOL are "applicable only with Rate Data Functions".

    On a pump whose selected phase is a stop, the VOL query that reads the
    volume units is refused - so the program has to be written first.
    """
    emulator = Ne1000Emulator(time_scale=1000.0, power_up_alarm=False)
    emulator.phase, emulator.functions[3] = 3, "STP"  # someone's program, phase 3 left selected
    assert emulator.receive(b"0VOL\r") == b"\x0200S?NA\x03"
    assert emulator.receive(b"0RAT\r") == b"\x0200S?NA\x03"
    device = pump(emulator, initial_contents_ml=0.0)
    await device.connect()
    assert emulator.phase == 1
    assert (emulator.functions[1], emulator.functions[2]) == ("RAT", "STP")
    result = await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result == {"syringe_contents_ml": 1.0, "delivered_ml": 1.0}


async def test_volume_units_are_changed_with_the_counters_cleared_first() -> None:
    """Sec. 7.1.2: at the keypad the units change only while "Volume Dispensed" reads 0.000.

    Whether VOL ML over RS-232 insists on that is not documented: the driver
    clears both counters first, which is right under either reading.
    """
    script = Script(
        [
            *CONNECT[:3],
            (b"0DIA\r", b"\x0200S4.699\x03"),  # B-D 1 mL, sec. 12.7: the pump's own units are uL (sec. 7.1.1)
            *CONNECT[4:8],
            (b"0VOL\r", b"\x0200S0.000UL\x03"),
            (b"0CLDINF\r", b"\x0200S\x03"),
            (b"0CLDWDR\r", b"\x0200S\x03"),
            (b"0VOLML\r", b"\x0200S\x03"),
            (b"0VOL\r", b"\x0200S0.000ML\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03"),  # the counters, in the units just set
        ]
    )
    device = pump(script, syringe_diameter_mm=4.699, syringe_volume_ml=1.0)
    await device.connect()
    assert all_used(script)


@pytest.mark.parametrize("needs_cleared_counters", [False, True])
async def test_volume_units_change_either_reading(needs_cleared_counters: bool) -> None:
    emulator = Ne1000Emulator(
        time_scale=1000.0, diameter_mm=4.699, units_need_cleared_counters=needs_cleared_counters
    )
    power_up = emulator.reset

    def in_use() -> None:  # labmux connects to a pump that was not switched off: its counters are not zero
        power_up()
        emulator.alarm, emulator.infused_ml = None, 0.25

    emulator.reset = in_use  # type: ignore[method-assign]
    in_use()
    if needs_cleared_counters:
        assert emulator.receive(b"0VOLML\r") == b"\x0200S?NA\x03"
    device = pump(emulator, syringe_diameter_mm=4.699, syringe_volume_ml=1.0)
    await device.connect()
    assert emulator.volume_units == "ML"
    assert emulator.infused_ml == 0.0


@pytest.mark.parametrize("basic_packets", ["com_error", "ignored"])
async def test_pump_left_in_safe_mode_either_reading(basic_packets: str) -> None:
    """Sec. 12.4: "If the Basic communications mode is used, check if the pump is in Safe
    communications mode."  What such a pump does with a Basic packet is not documented."""
    emulator = Ne1000Emulator(safe_mode=True, safe_mode_basic_packets=basic_packets)  # type: ignore[arg-type]
    device = pump(emulator)
    expected = CommandTimeoutError if basic_packets == "ignored" else CommunicationError
    with pytest.raises(expected) as caught:
        await device.connect()
    assert "Safe mode" in (caught.value.hint or "")
    assert "02 08 53 41 46 30 55 43 03" in (caught.value.hint or "")  # sec. 10.2.2
    assert emulator.received == [b"0\r"]


# ---------------------------------------------------------------------------
# the selected phase (manual sec. 10.4.1)


@pytest.mark.parametrize(
    ("selected", "afterwards"),
    [(b"\x0200S02\x03", b"\x0200S01\x03"), (b"\x0200S2\x03", b"\x0200S1\x03")],
)
async def test_stroke_selects_phase_1_when_another_phase_is_selected(
    selected: bytes, afterwards: bytes
) -> None:
    """Sec. 10.4.1: "During a Pumping Program's operation, the currently selected Phase can change
    automatically."  RAT, VOL and DIR go to the selected phase; RUN starts phase 1 (sec. 10.4.2)."""
    device, script = await scripted(
        [
            *READY[:3],
            (b"0PHN\r", selected),
            (b"0PHN1\r", b"\x0200S\x03"),
            (b"0PHN\r", afterwards),
            *INFUSE_1_ML[4:],
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert result == {"syringe_contents_ml": 4.0, "delivered_ml": 1.0}


async def test_stroke_is_refused_if_phase_1_cannot_be_selected() -> None:
    device, script = await scripted(
        [
            *READY[:3],
            (b"0PHN\r", b"\x0200S02\x03"),
            (b"0PHN1\r", b"\x0200S\x03"),
            (b"0PHN\r", b"\x0200S02\x03"),
        ],
        initial_contents_ml=5.0,
    )
    with pytest.raises(DeviceError, match="phase 2") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert caught.value.hint
    assert all_used(script)  # no setting and no RUN was sent
    assert await device.read("syringe_contents_ml") == 5.0


@pytest.mark.parametrize("settings_on_any_phase", [False, True])
async def test_second_stroke_when_the_selected_phase_follows_the_program(settings_on_any_phase: bool) -> None:
    """With phase 2 (the stop) left selected, the next stroke's settings are refused with ?NA -
    or, on a pump that stores them all the same, read back correctly while RUN repeats the
    stroke before.  Either way the driver has to select phase 1 first."""
    device, emulator = await connected(
        initial_contents_ml=20.0,
        emulator={"selected_phase_follows_program": True, "settings_on_any_phase": settings_on_any_phase},
    )
    await device.invoke("infuse", {"volume_ml": 5.0, "flow_rate_ml_min": 20.0})
    assert emulator.receive(b"0PHN\r") == b"\x0200S02\x03"
    expected = b"\x0200S0.000ML\x03" if settings_on_any_phase else b"\x0200S?NA\x03"
    assert emulator.receive(b"0VOL\r") == expected
    mark = len(emulator.received)
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert sent_since(emulator, mark)[:6] == [b"0\r", b"0DIA\r", b"0DIS\r", b"0PHN\r", b"0PHN1\r", b"0PHN\r"]
    assert result == {"syringe_contents_ml": 14.0, "delivered_ml": 1.0}
    first = emulator.phases[1]
    assert (first.rate, first.rate_units, first.target, first.direction) == (60.0, "MH", 1.0, "INF")


@pytest.mark.parametrize(("digits", "reply"), [(1, b"\x0200S1\x03"), (2, b"\x0200S01\x03")])
async def test_one_or_two_digit_phase_number(digits: int, reply: bytes) -> None:
    device, emulator = await connected(initial_contents_ml=0.0, emulator={"phase_digits": digits})
    mark = len(emulator.received)
    result = await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result["delivered_ml"] == 1.0
    assert reply in emulator.sent
    assert b"0PHN1\r" not in sent_since(emulator, mark)  # no needless write to the pump's memory


# ---------------------------------------------------------------------------
# what the pump's counter says about a stroke


async def test_volume_read_back_as_zero_is_not_accepted() -> None:
    """Sec. 6.7.1: a "Volume to be Dispensed" of 0.0 means the pump "will pump continuously"."""
    device, script = await scripted(
        [
            *READY,
            (b"0CLDWDR\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S60.00UH\x03"),
            (b"0VOL\r", b"\x0200S5.000ML\x03"),
            (b"0DIR\r", b"\x0200SWDR\x03"),
            (b"0VOL0.001\r", b"\x0200S\x03"),  # only the volume differs
            (b"0RAT\r", b"\x0200S60.00UH\x03"),
            (b"0VOL\r", b"\x0200S0.000ML\x03"),
            (b"0DIR\r", b"\x0200SWDR\x03"),
            CLEARED,
        ],
        initial_contents_ml=0.0,
    )
    with pytest.raises(DeviceError, match=r"volume 0\.000ML instead of 0\.001ML"):
        await device.invoke("withdraw", {"volume_ml": 0.001, "flow_rate_ml_min": 0.001})
    assert all_used(script)  # RUN was not sent
    assert await device.read("syringe_contents_ml") == 0.0


async def test_run_answered_in_the_wrong_direction_is_stopped_at_once() -> None:
    """The reply to RUN carries the pump's new status (F27: 0RUN -> 00I for an infusion)."""
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200W\x03"),
            (b"0STP\r", b"\x0200P\x03"),
            (b"0DIS\r", b"\x0200PI0.000W0.004ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    with pytest.raises(DeviceError, match="withdrawing, not infusing") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert caught.value.details["pump_stopped"] is True
    assert await device.read("syringe_contents_ml") is None


async def test_pump_that_moves_more_than_the_stroke_is_stopped_at_the_next_poll() -> None:
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200I\x03"),
            (b"0DIS\r", b"\x0200II1.250W0.000ML\x03"),  # still infusing, past the 1 mL it was sent
            (b"0STP\r", b"\x0200P\x03"),
            (b"0DIS\r", b"\x0200PI1.262W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    with pytest.raises(DeviceError, match=r"has moved 1\.25 mL in a stroke of 1 mL") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert caught.value.details["delivered_ml"] == 1.262
    assert caught.value.details["pump_stopped"] is True
    assert await device.read("syringe_contents_ml") is None


async def test_stroke_that_ends_with_more_than_its_volume_is_not_a_success() -> None:
    """Phase 1 still held the stroke before (5 mL): the pump is stopped, but it did not do what was asked."""
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI5.000W0.000ML\x03"),
            (b"0STP\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI5.000W0.000ML\x03"),
        ],
        initial_contents_ml=10.0,
    )
    with pytest.raises(DeviceError, match="has moved 5 mL in a stroke of 1 mL") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert caught.value.details["delivered_ml"] == 5.0
    assert await device.read("syringe_contents_ml") is None


async def test_tiny_stroke_in_microlitres_that_did_not_move_is_not_complete() -> None:
    """An SGE 5 uL syringe (0.343 mm, sec. 12.7): a stroke of 0.5 uL whose counter stays at zero.

    The completion check used to allow 0.0005 mL of slack whatever the unit -
    all of this stroke.
    """
    script = Script(
        [
            *CONNECT[:3],
            (b"0DIA\r", b"\x0200S0.343\x03"),
            *CONNECT[4:8],
            (b"0VOL\r", b"\x0200S0.000UL\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000UL\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIA\r", b"\x0200S0.343\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000UL\x03"),
            (b"0PHN\r", b"\x0200S01\x03"),
            (b"0CLDWDR\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S0.000MH\x03"),
            (b"0VOL\r", b"\x0200S0.000UL\x03"),
            (b"0DIR\r", b"\x0200SINF\x03"),
            (b"0DIRWDR\r", b"\x0200S\x03"),
            (b"0RAT240.0UH\r", b"\x0200S\x03"),
            (b"0VOL0.500\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S240.0UH\x03"),
            (b"0VOL\r", b"\x0200S0.500UL\x03"),
            (b"0DIR\r", b"\x0200SWDR\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000UL\x03"),
            (b"0RUN\r", b"\x0200S\x03"),  # acknowledged, but the pump is not withdrawing
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000UL\x03"),
            (b"0STP\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI0.000W0.000UL\x03"),
        ]
    )
    device = pump(script, syringe_diameter_mm=0.343, syringe_volume_ml=0.005, initial_contents_ml=0.0)
    await device.connect()
    with pytest.raises(CommandStoppedError, match=r"stopped after 0 of 0\.0005 mL") as caught:
        await device.invoke("withdraw", {"volume_ml": 0.0005, "flow_rate_ml_min": 0.004})
    assert all_used(script)
    assert caught.value.details["delivered_ml"] == 0.0
    assert await device.read("syringe_contents_ml") is None


async def test_contents_are_counted_without_float_noise() -> None:
    device, _ = await connected(initial_contents_ml=0.0)
    result = {}
    for _ in range(3):
        result = await device.invoke("withdraw", {"volume_ml": 0.1, "flow_rate_ml_min": 20.0})
    assert result == {"syringe_contents_ml": 0.3, "delivered_ml": 0.1}


# ---------------------------------------------------------------------------
# a stroke that failed, and whether the pump was stopped


async def test_failed_stroke_whose_stop_is_not_confirmed_takes_the_device_out_of_service() -> None:
    script = Script(
        [
            *CONNECT,
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200P\x03"),  # someone pressed Start/Stop ...
            (b"0DIS\r", b"\x0200PI0.250W0.000ML\x03"),
            (b"0STP\r", b"\x0200I\x03"),  # ... and pressed it again: whatever STP did, it is infusing
            (b"0STP\r", b"\x0200I\x03"),
            (b"0STP\r", b"\x0200I\x03"),
        ]
    )
    device = pump(script, initial_contents_ml=5.0)
    ctx = CallContext(actor="pat", source="test", approver=Approver(True), approver_trust="operator")
    async with lab_with(device) as lab:
        job = await lab.execute("pump_1", "infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0}, ctx=ctx)
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == "outcome_unknown"
        assert "became paused during the stroke" in job.error["message"]
        assert "did not confirm that it stopped" in job.error["message"]
        assert "infusing" in job.error["message"]
        # The lab words it as for any outcome it cannot know (OutcomeUnknownError), and keeps the
        # driver's own advice - the pump's Start/Stop key - ahead of its own.
        assert "may still be acting" in job.error["message"]
        assert "must look at the instrument" in job.error["hint"]
        assert "may still be moving" in job.error["hint"]
        assert "Start/Stop key" in job.error["hint"]
        assert job.error["details"]["pump_stopped"] is False
        assert job.error["details"]["delivered_ml"] is None
        assert job.error["details"]["requested_ml"] == 1.0
        assert job.error["retryable"] is False
        # Nothing more is sent to it until an operator has looked at it and reconnected it.
        assert device.state is DeviceState.ERROR
        assert await device.read("syringe_contents_ml") is None
    assert all_used(script)


async def test_stop_confirmed_by_a_stale_reply_is_caught_by_the_counter_reply() -> None:
    """RUN stays unanswered, and the reply taken for STP's may be RUN's late one.

    The DIS reply that follows carries the status again (F27: 00II1.234W0.000ML
    while infusing): if it says the pump moves, STP is sent once more.
    """
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b""),  # no reply in time: nobody knows whether the pump started
            (b"0STP\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200II0.012W0.000ML\x03"),  # it did, and it is infusing
            (b"0STP\r", b"\x0200P\x03"),
            (b"0DIS\r", b"\x0200PI0.020W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    with pytest.raises(CommandTimeoutError, match="'RUN'") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert caught.value.details["pump_stopped"] is True
    assert caught.value.details["delivered_ml"] == 0.02
    assert await device.read("syringe_contents_ml") is None


@pytest.mark.parametrize("while_busy", ["carried_out_late", "dropped"])
async def test_stop_after_an_unanswered_poll_either_reading(while_busy: str) -> None:
    """Sec. 10.2: the pump "will not accept any further communications until the current command
    has been processed", and "command processing is delayed" while someone uses the keypad.

    Whether a command sent meanwhile is lost or carried out late is not said.
    """
    device, emulator = await connected(initial_contents_ml=0.0, emulator={"commands_while_busy": while_busy})
    original_receive = emulator.receive
    polls = 0

    def answer_the_first_poll_late(data: bytes) -> bytes:
        nonlocal polls
        if data == b"0\r" and emulator.state == "W":
            polls += 1
            if polls == 1:
                emulator.withhold_replies = 1
        return original_receive(data)

    emulator.receive = answer_the_first_poll_late  # type: ignore[method-assign]
    with pytest.raises(CommandTimeoutError, match="status query") as caught:
        await device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 1.0})
    assert caught.value.details["pump_stopped"] is True
    assert emulator.state in ("S", "P")
    assert emulator.dropped == ([b"0STP\r"] if while_busy == "dropped" else [])
    assert emulator.received.count(b"0STP\r") == 2
    assert await device.read("syringe_contents_ml") is None


async def test_cancellation_while_run_is_unanswered_still_stops_the_pump() -> None:
    device, emulator = await connected(initial_contents_ml=0.0, emulator={"commands_while_busy": "dropped"})
    original_receive = emulator.receive

    def answer_run_late(data: bytes) -> bytes:
        if data == b"0RUN\r":
            emulator.withhold_replies = 1
        return original_receive(data)

    emulator.receive = answer_run_late  # type: ignore[method-assign]
    task = asyncio.ensure_future(device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 1.0}))
    while emulator.state != "W" and not task.done():
        await asyncio.sleep(0.002)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The first STP reached a pump that was still busy with RUN; the second one stopped it.
    assert emulator.dropped == [b"0STP\r"]
    assert emulator.state == "P"
    contents = await device.read("syringe_contents_ml")
    assert contents == pytest.approx(emulator.withdrawn_ml, abs=0.002)


# ---------------------------------------------------------------------------
# rates at the edges of the syringe's range (manual sec. 12.5 and 12.7)


async def test_rate_at_the_top_of_the_range_is_not_rounded_above_it() -> None:
    """Sec. 12.7, B-D 10 mL (14.43 mm): maximum rate 500.4 mL/hr.

    5.1005 cm/min (sec. 12.5) times the cross-section is 500.48 mL/hr, which
    four digits would round to 500.5 - above the table, and refused (?OOR).
    """
    device, emulator = await connected(
        syringe_diameter_mm=14.43, syringe_volume_ml=10.0, initial_contents_ml=0.0
    )
    top = device.commands["withdraw"].params["properties"]["flow_rate_ml_min"]["maximum"]
    assert top * 60 == pytest.approx(500.48, abs=0.005)
    mark = len(emulator.received)
    result = await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": top})
    assert b"0RAT500.4MH\r" in sent_since(emulator, mark)
    assert result["delivered_ml"] == 1.0


async def test_rate_at_the_bottom_of_the_range_is_not_rounded_below_it() -> None:
    """Sec. 12.7, B-D 1 mL (4.699 mm): minimum rate 0.73 uL/hr.

    0.004205 cm/hr (sec. 12.5) times the cross-section is 0.7292 uL/hr, which
    three decimals would round to 0.729 - below the table.
    """
    emulator = Ne1000Emulator(time_scale=100_000.0)
    device = pump(
        emulator,
        syringe_diameter_mm=4.699,
        syringe_volume_ml=1.0,
        time_scale=100_000.0,
        initial_contents_ml=0.0,
    )
    await device.connect()
    bottom = device.commands["withdraw"].params["properties"]["flow_rate_ml_min"]["minimum"]
    assert bottom * 60_000 == pytest.approx(0.7292, abs=0.00005)
    mark = len(emulator.received)
    result = await device.invoke("withdraw", {"volume_ml": 0.001, "flow_rate_ml_min": bottom})
    assert b"0RAT0.730UH\r" in sent_since(emulator, mark)
    assert result["delivered_ml"] == 0.001


# ---------------------------------------------------------------------------
# a stop that arrives while a stroke is being prepared


def stop_arrives_during(
    device: Ne1000SyringePump,
    emulator: Ne1000Emulator,
    request: bytes,
    stop: Callable[[], Awaitable[Any]],
    *,
    nth: int = 1,
) -> list[asyncio.Future[Any]]:
    """Have ``stop`` called while the reply to the ``nth`` ``request`` from now is on its way.

    On a real line every exchange takes some milliseconds; a stop that is
    asked for meanwhile waits for the line and is sent next.  Here the reply
    to ``request`` is held back until the driver's stop() has been called.
    """
    transport = device.transport
    assert isinstance(transport, EmulatedTransport)
    original_receive, original_stop = emulator.receive, device.stop
    called = asyncio.Event()
    started: list[asyncio.Future[Any]] = []
    seen = 0

    async def noted_stop() -> None:
        called.set()
        await original_stop()

    async def reply_once_the_stop_is_asked_for(reply: bytes) -> None:
        await called.wait()
        transport.inject(reply)

    def receive(data: bytes) -> bytes:
        nonlocal seen
        reply = original_receive(data)
        seen += data == request
        if data == request and seen == nth and not started:
            started.append(asyncio.ensure_future(stop()))
            started.append(asyncio.ensure_future(reply_once_the_stop_is_asked_for(reply)))
            return b""
        return reply

    device.stop = noted_stop  # type: ignore[method-assign]
    emulator.receive = receive  # type: ignore[method-assign]
    return started


@pytest.mark.parametrize(
    ("during", "nth"),
    [
        (b"0\r", 1),
        (b"0DIS\r", 1),
        (b"0CLDWDR\r", 1),
        (b"0VOL5.000\r", 1),
        (b"0DIR\r", 1),
        (b"0DIS\r", 2),  # the last exchange before RUN
    ],
)
async def test_stop_while_a_stroke_is_being_prepared_keeps_it_from_starting(during: bytes, nth: int) -> None:
    """stop_syringe: "Halt the plunger where it is."

    While the stroke's settings are sent the pump is at rest, so it confirms
    the STP (F27: 00S) - and the RUN that follows it would start the plunger
    after a stop that someone was told had worked.
    """
    device, emulator = await connected(initial_contents_ml=0.0, reply_timeout_s=0.5)
    mark = len(emulator.received)
    started = stop_arrives_during(
        device, emulator, during, lambda: device.invoke("stop_syringe", {}), nth=nth
    )
    with pytest.raises(CommandStoppedError, match="told to stop.*RUN was not sent") as caught:
        await device.invoke("withdraw", {"volume_ml": 5.0, "flow_rate_ml_min": 20.0})
    await asyncio.gather(*started)
    sent = sent_since(emulator, mark)
    at = [index for index, packet in enumerate(sent) if packet == during][nth - 1]
    assert sent[at + 1] == b"0STP\r"  # the stop went out next ...
    assert emulator.sent[mark + at + 1] == b"\x0200S\x03"  # ... and was confirmed
    assert b"0RUN\r" not in sent
    assert caught.value.hint
    assert (emulator.state, emulator.withdrawn_ml) == ("S", 0.0)
    assert await device.read("syringe_contents_ml") == 0.0  # nothing moved: the level is still known


async def test_stop_command_through_a_lab_while_a_stroke_is_being_prepared() -> None:
    """A stop command is not queued behind the stroke: the lab runs it at once, beside it."""
    emulator = Ne1000Emulator(time_scale=1000.0)
    device = pump(emulator, initial_contents_ml=0.0, reply_timeout_s=0.5)
    ctx = CallContext(actor="pat", source="test", approver=Approver(True), approver_trust="operator")
    async with lab_with(device) as lab:
        started = stop_arrives_during(
            device, emulator, b"0DIS\r", lambda: lab.execute("pump_1", "stop_syringe", {}, ctx=ctx), nth=2
        )
        job = await lab.execute("pump_1", "withdraw", {"volume_ml": 5.0, "flow_rate_ml_min": 20.0}, ctx=ctx)
        stop_job, _ = await asyncio.gather(*started)
        assert stop_job.state is JobState.SUCCEEDED, stop_job.error
        # Ended by the stop: cancelled, whether the stroke noticed it first or the lab ended it.
        assert job.state is JobState.CANCELLED
        assert job.error is not None
        assert job.error["code"] == "stopped"
        assert device.state is DeviceState.IDLE
        assert (await lab.read("pump_1", ["syringe_contents_ml"]))["syringe_contents_ml"]["value"] == 0.0
    assert b"0STP\r" in emulator.received
    assert b"0RUN\r" not in emulator.received
    assert emulator.withdrawn_ml == 0.0


async def test_stop_after_run_was_sent_fails_the_stroke_and_leaves_the_pump_at_rest() -> None:
    """The other side of that moment: RUN is out, the stop's STP follows it on the line."""
    device, emulator = await connected(initial_contents_ml=0.0, reply_timeout_s=0.5)
    started = stop_arrives_during(device, emulator, b"0RUN\r", lambda: device.invoke("stop_syringe", {}))
    with pytest.raises(CommandStoppedError, match="paused during the stroke") as caught:
        await device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 1.0})
    await asyncio.gather(*started)
    assert caught.value.details["pump_stopped"] is True
    assert emulator.state in ("S", "P")
    assert emulator.withdrawn_ml < 50.0
    assert await device.read("syringe_contents_ml") is None


# ---------------------------------------------------------------------------
# what an alarm reply means for the command it answers (F24: a reading, not the manual's words)


@pytest.mark.parametrize("alarm_blocks_command", [True, False])
async def test_alarm_in_answer_to_run_either_reading(alarm_blocks_command: bool) -> None:
    """Sec. 10.3: an alarm "must be acknowledged before any data is changed or the pump is started".

    Whether the RUN that was answered with the alarm started the pump or
    not, the driver sends STP, never RUN again, and reports what the counter
    shows.
    """
    device, emulator = await connected(
        initial_contents_ml=10.0, emulator={"alarm_blocks_command": alarm_blocks_command}
    )
    emulator.raise_alarm("E", on_command="RUN")
    mark = len(emulator.received)
    with pytest.raises(DeviceError) as caught:
        await device.invoke("infuse", {"volume_ml": 5.0, "flow_rate_ml_min": 1.0})
    assert caught.value.device_code == "A?E"
    # The message does not claim more than the manual says: "taken as", under either reading.
    assert "in answer to 'RUN', which is taken as not carried out" in caught.value.message
    assert caught.value.details["pump_stopped"] is True
    assert b"\x0200A?E\x03" in emulator.sent
    sent = sent_since(emulator, mark)
    assert sent.count(b"0RUN\r") == 1
    assert sent[sent.index(b"0RUN\r") + 1 :] == [b"0STP\r", b"0DIS\r"]
    assert emulator.state == ("S" if alarm_blocks_command else "P")  # at rest under either reading
    assert await device.read("syringe_contents_ml") is None


# ---------------------------------------------------------------------------
# the syringe diameter after connect (manual sec. 7.1)


async def test_stroke_is_refused_when_the_diameter_was_changed_at_the_keypad() -> None:
    """Sec. 7.1: the diameter can be set at the keypad whenever the program is not operating.

    The pump turns volumes into plunger travel with it.  50 mL are 90 mm in
    the B-D 60 mL syringe of the configuration (26.59 mm) and 306 mm at the
    14.43 mm of a B-D 10 mL syringe (sec. 12.7) - and the pump's counter
    reads 50 mL either way.
    """
    device, script = await scripted(
        [(b"0\r", b"\x0200S\x03"), (b"0DIA\r", b"\x0200S14.43\x03")], initial_contents_ml=0.0
    )
    with pytest.raises(
        InterlockError, match=r"diameter of 14\.43 mm, the configuration says 26\.59 mm"
    ) as caught:
        await device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 5.0})
    assert all_used(script)  # nothing was set, RUN was not sent
    assert "reconnect" in (caught.value.hint or "")
    assert await device.read("syringe_contents_ml") is None  # another diameter: probably another syringe


async def test_reconnect_writes_the_configured_diameter_again() -> None:
    device, emulator = await connected(initial_contents_ml=0.0)
    assert emulator.receive(b"0DIA14.43\r") == b"\x0200S\x03"  # as the keypad would
    with pytest.raises(InterlockError, match="diameter"):
        await device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 5.0})
    assert b"0RUN\r" not in emulator.received
    await device.disconnect()
    await device.connect()
    assert emulator.diameter_mm == 26.59
    result = await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert result == {"syringe_contents_ml": None, "delivered_ml": 1.0}


# ---------------------------------------------------------------------------
# several pumps on one line (manual sec. 10.2)


class Line(Emulator):
    """Several emulated pumps on one line: each sees every request and answers its own."""

    def __init__(self, *pumps: Ne1000Emulator) -> None:
        self.pumps = pumps
        #: Bytes that arrive late: on the line in front of the next reply.
        self.late = b""

    def reset(self) -> None:
        for one in self.pumps:
            one.reset()

    def receive(self, data: bytes) -> bytes:
        out = b"".join(one.receive(data) for one in self.pumps)
        if out and self.late:
            out, self.late = self.late + out, b""
        return out


async def test_late_reply_of_another_pump_on_the_line_is_skipped() -> None:
    """Sec. 10.2: pumps "ignore all commands that do not have their defined network address", and
    every reply carries the address of the pump that sent it (sec. 10.2.2).

    A reply from address 1 or 10 is therefore not the answer to a request to
    address 0 - not even when it reports an alarm.  This pump's own follows.
    """
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0201S\x03\x0200I\x03"),
            (b"0DIS\r", b"\x0201A?S\x03\x0210SI0.000W20.00ML\x03\x0200II0.500W0.000ML\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert result == {"syringe_contents_ml": 4.0, "delivered_ml": 1.0}


async def test_reply_of_another_pump_and_none_of_this_one_is_an_error() -> None:
    device, script = await scripted([(b"0STP\r", b"\x0201P\x03")] * 3, reply_timeout_s=0.03)
    with pytest.raises(CommunicationError, match="comes from address 1, not 0") as caught:
        await device.stop()
    assert all_used(script)  # another pump being paused says nothing about this one: asked three times
    assert "did not answer" in (caught.value.hint or "")


async def test_two_pumps_on_one_line() -> None:
    first = Ne1000Emulator(address=0, time_scale=1000.0)
    second = Ne1000Emulator(address=1, time_scale=1000.0)
    line = Line(first, second)
    transport = EmulatedTransport(line)
    pump_0 = Ne1000SyringePump(
        "pump_0", transport=transport, options={**OPTIONS, "initial_contents_ml": 10.0}
    )
    pump_1 = Ne1000SyringePump(
        "pump_1", transport=transport, options={**OPTIONS, "address": 1, "initial_contents_ml": 0.0}
    )
    await pump_0.connect()
    await pump_1.connect()
    # Both at once: the driver holds the line for each request and its reply.
    infused, withdrawn = await asyncio.gather(
        pump_0.invoke("infuse", {"volume_ml": 2.0, "flow_rate_ml_min": 20.0}),
        pump_1.invoke("withdraw", {"volume_ml": 3.0, "flow_rate_ml_min": 20.0}),
    )
    assert infused == {"syringe_contents_ml": 8.0, "delivered_ml": 2.0}
    assert withdrawn == {"syringe_contents_ml": 3.0, "delivered_ml": 3.0}
    assert (first.infused_ml, second.withdrawn_ml) == (2.0, 3.0)
    # Pump 0 answers something late (F27: 00S), while pump 1 is in the middle of a stroke.
    # 50 mL at 5 mL/min: 0.6 s at time_scale 1000, still under way when the late answer comes.
    stroke = asyncio.ensure_future(pump_1.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 5.0}))
    while second.state != "W" and not stroke.done():
        await asyncio.sleep(0.001)
    line.late = b"\x0200S\x03\x0200S\x03"
    assert await stroke == {"syringe_contents_ml": 53.0, "delivered_ml": 50.0}
    assert line.late == b""  # it arrived during the stroke, and the stroke went on


# ---------------------------------------------------------------------------
# whoever calls, and whatever goes wrong (manual sec. 6.7.1 and 10.4.2)


@pytest.mark.parametrize(
    ("volume_ml", "rate_ml_min"),
    [(0.0, 5.0), (-1.0, 5.0), (float("nan"), 5.0), (float("inf"), 5.0), (1.0, 0.0), (1.0, float("nan"))],
)
async def test_volume_of_zero_never_reaches_the_pump(volume_ml: float, rate_ml_min: float) -> None:
    """Sec. 6.7.1: with a "Volume to be Dispensed" of 0.0 the pump runs until someone stops it.

    ``invoke`` and the lab refuse a volume of 0 from the capability's schema.
    The command itself, called directly, must not turn it into ``0VOL0.000``
    followed by ``0RUN``.
    """
    device, script = await scripted([], initial_contents_ml=30.0)
    with pytest.raises(InvalidParametersError, match="above zero"):
        await device.infuse(volume_ml, rate_ml_min)
    with pytest.raises(InvalidParametersError, match="above zero"):
        await device.precheck("withdraw", {"volume_ml": volume_ml, "flow_rate_ml_min": rate_ml_min})
    assert all_used(script)  # nothing at all was sent
    assert await device.read("syringe_contents_ml") == 30.0


async def test_fault_that_is_not_the_pumps_still_stops_the_plunger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once RUN was sent, whatever ends the stroke is followed by STP (sec. 10.4.2)."""
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200I\x03"),
            (b"0DIS\r", b"\x0200II0.250W0.000ML\x03"),
            (b"0STP\r", b"\x0200P\x03"),
            (b"0DIS\r", b"\x0200PI0.250W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("a fault that is not the pump's")

    monkeypatch.setattr("labmux.drivers.newera.report_progress", broken)
    with pytest.raises(RuntimeError, match="not the pump's"):
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)  # STP was sent, and the counter read
    assert await device.read("syringe_contents_ml") is None


# ---------------------------------------------------------------------------
# the pump's counters as a witness (manual sec. 6.9 and 7.6)


async def at_rest(emulator: Ne1000Emulator) -> None:
    """Wait, in scaled time, until the emulated pump has finished what it is doing."""
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        emulator.receive(b"0\r")
        if emulator.state == "S":
            return
        await asyncio.sleep(0.002)
    raise AssertionError("the emulated pump did not come to rest")


async def test_stroke_is_refused_when_the_counters_show_that_the_plunger_was_moved() -> None:
    """Sec. 6.9: the Start/Stop key starts the pumping program - phase 1, which is the last stroke.

    The driver cannot see the key, but the pump's counter goes on counting
    (F27's format: 00SI1.000W0.000ML after the stroke; 2.000 after the key).
    """
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
            # The next stroke: the counter no longer reads what the driver read last.
            (b"0\r", b"\x0200S\x03"),
            (b"0DIA\r", b"\x0200S26.59\x03"),
            (b"0DIS\r", b"\x0200SI2.000W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    first = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert first == {"syringe_contents_ml": 4.0, "delivered_ml": 1.0}
    with pytest.raises(InterlockError, match=r"infused 1 -> 2 mL.*RUN was not sent") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)  # nothing was cleared or set
    assert "declare_syringe_contents" in (caught.value.hint or "")
    assert await device.read("syringe_contents_ml") is None


async def test_stroke_goes_ahead_when_the_counters_read_what_they_read_last() -> None:
    finish = [
        (b"0RUN\r", b"\x0200I\x03"),
        (b"0\r", b"\x0200S\x03"),
        (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
    ]
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            *finish,
            *READY[:2],
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),  # as the first stroke left it
            (b"0PHN\r", b"\x0200S01\x03"),
            *SAME_AGAIN,
            *finish,
        ],
        initial_contents_ml=5.0,
    )
    for expected in (4.0, 3.0):
        result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
        assert result == {"syringe_contents_ml": expected, "delivered_ml": 1.0}
    assert all_used(script)


async def test_counter_cleared_for_a_stroke_that_was_refused_is_not_taken_for_keypad_use() -> None:
    """The driver's own CLD changes the counter too (F27: 0RAT9999MM -> 00S?OOR is the refusal here)."""
    finish = [
        (b"0RUN\r", b"\x0200I\x03"),
        (b"0\r", b"\x0200S\x03"),
        (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
    ]
    device, script = await scripted(
        [
            *INFUSE_1_ML,
            *finish,
            # Second stroke, at another rate: the counter is cleared, then the pump refuses the rate.
            *READY[:2],
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
            (b"0PHN\r", b"\x0200S01\x03"),
            *SAME_AGAIN[:-1],
            (b"0RAT120.0MH\r", b"\x0200S?OOR\x03"),
            # Third stroke: the counter reads zero, by the driver's own doing.
            *READY,
            *SAME_AGAIN,
            *finish,
        ],
        initial_contents_ml=5.0,
    )
    await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    with pytest.raises(DeviceError) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 2.0})
    assert caught.value.device_code == "?OOR"
    assert await device.read("syringe_contents_ml") == 4.0  # refused before RUN: nothing moved
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert result == {"syringe_contents_ml": 3.0, "delivered_ml": 1.0}
    assert all_used(script)


async def test_start_key_between_two_strokes_makes_the_fill_level_unknown() -> None:
    device, emulator = await connected(initial_contents_ml=0.0)
    await device.invoke("withdraw", {"volume_ml": 30.0, "flow_rate_ml_min": 20.0})
    assert emulator.receive(b"0RUN\r") == b"\x0200W\x03"  # the Start key: phase 1 once more
    await at_rest(emulator)
    # The 60 mL syringe is full now; by the driver's count it holds 30 mL.
    assert emulator.withdrawn_ml == pytest.approx(60.0)
    mark = len(emulator.received)
    with pytest.raises(InterlockError, match=r"withdrawn 30 -> 60 mL"):
        await device.invoke("withdraw", {"volume_ml": 30.0, "flow_rate_ml_min": 20.0})
    assert sent_since(emulator, mark) == [b"0\r", b"0DIA\r", b"0DIS\r"]
    assert await device.read("syringe_contents_ml") is None
    # An operator looks at the syringe and declares what it holds; work goes on from there.
    await device.invoke("declare_syringe_contents", {"contents_ml": 60.0})
    result = await device.invoke("infuse", {"volume_ml": 10.0, "flow_rate_ml_min": 20.0})
    assert result == {"syringe_contents_ml": 50.0, "delivered_ml": 10.0}


async def test_volume_units_changed_at_the_keypad_refuse_the_stroke_and_no_number_is_sent() -> None:
    """Sec. 7.1.2: the keypad can switch the volume units.  0VOL5.000 would then mean 5 uL.

    The read-back 00S5.000UL has the shape of F27's 00S5.000ML with the other
    unit of the manual's grammar (sec. 10.4.1: UL | ML).
    """
    device, script = await scripted(
        [
            *READY,
            (b"0CLDINF\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S20.00MM\x03"),
            (b"0VOL\r", b"\x0200S5.000UL\x03"),
            (b"0DIR\r", b"\x0200SINF\x03"),
        ],
        initial_contents_ml=10.0,
    )
    with pytest.raises(
        InterlockError, match=r"counts volumes in UL.*set it to ML.*RUN was not sent"
    ) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)  # no 0VOL1.000, no 0RUN
    assert "Reconnect" in (caught.value.hint or "")
    assert await device.read("syringe_contents_ml") == 10.0


async def test_start_key_before_the_first_stroke_is_noticed() -> None:
    """Sec. 6.9 between connect and the first stroke: the key runs what the pump still holds.

    The configuration says what the syringe held when the device was
    connected.  The driver reads the counters at the end of connect (the last
    exchange of CONNECT: zero) and the first stroke compares.  The reply is
    the one real capture in the findings, F27's 10SI0.000W20.00ML, at address 0.
    """
    device, script = await scripted(
        [
            (b"0\r", b"\x0200S\x03"),
            (b"0DIA\r", b"\x0200S26.59\x03"),
            (b"0DIS\r", b"\x0200SI0.000W20.00ML\x03"),
        ],
        initial_contents_ml=30.0,
    )
    with pytest.raises(InterlockError, match=r"withdrawn 0 -> 20 mL.*RUN was not sent"):
        await device.invoke("withdraw", {"volume_ml": 30.0, "flow_rate_ml_min": 20.0})
    assert all_used(script)  # nothing was cleared or set, and RUN was not sent
    assert await device.read("syringe_contents_ml") is None


async def test_declaring_the_contents_reads_the_counters_and_covers_what_the_keypad_did_before() -> None:
    """The only thing declare_syringe_contents sends is the query DIS (F27's captured data field)."""
    device, script = await scripted(
        [
            (b"0DIS\r", b"\x0200SI0.000W20.00ML\x03"),  # 20 mL were withdrawn at the keypad since connect
            # The stroke after the declaration: the counters read what they read then.
            (b"0\r", b"\x0200S\x03"),
            (b"0DIA\r", b"\x0200S26.59\x03"),
            (b"0DIS\r", b"\x0200SI0.000W20.00ML\x03"),
            (b"0PHN\r", b"\x0200S01\x03"),
            *INFUSE_1_ML[len(READY) : -1],
            (b"0DIS\r", b"\x0200SI0.000W20.00ML\x03"),
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI1.000W20.00ML\x03"),
        ],
        initial_contents_ml=0.0,
    )
    assert await device.invoke("declare_syringe_contents", {"contents_ml": 20.0}) == {
        "syringe_contents_ml": 20.0
    }
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert result == {"syringe_contents_ml": 19.0, "delivered_ml": 1.0}
    assert all_used(script)


async def test_start_key_after_a_declaration_is_noticed() -> None:
    device, emulator = await connected(initial_contents_ml=0.0)
    await device.invoke("withdraw", {"volume_ml": 20.0, "flow_rate_ml_min": 20.0})
    assert emulator.receive(b"0RUN\r") == b"\x0200W\x03"  # the Start key: 20 mL more
    await at_rest(emulator)
    mark = len(emulator.received)
    # An operator reads 40 mL off the barrel and declares it: that covers what the key did.
    await device.invoke("declare_syringe_contents", {"contents_ml": 40.0})
    assert sent_since(emulator, mark) == [b"0DIS\r"]
    assert emulator.receive(b"0RUN\r") == b"\x0200W\x03"  # the key once more, after the declaration
    await at_rest(emulator)
    with pytest.raises(InterlockError, match=r"withdrawn 40 -> 60 mL"):
        await device.invoke("infuse", {"volume_ml": 10.0, "flow_rate_ml_min": 20.0})
    assert await device.read("syringe_contents_ml") is None


@pytest.mark.parametrize(
    ("answer", "error", "level_afterwards"),
    [
        ([], CommandTimeoutError, 5.0),  # no reply: the old level stands, the error says why
        ([(b"0DIS\r", b"\x0200A?S\x03")], DeviceError, None),  # sec. 10.3: stalled; any alarm voids the count
        ([(b"0DIS\r", b"\x0200S?COM\x03")], DeviceError, 5.0),
        ([(b"0DIS\r", b"\x0200S\x03")], CommunicationError, 5.0),  # a reply to something else
    ],
)
async def test_nothing_is_declared_if_the_counters_cannot_be_read(
    answer: list[tuple[bytes, bytes]], error: type[Exception], level_afterwards: float | None
) -> None:
    device, script = await scripted(answer, initial_contents_ml=5.0)
    with pytest.raises(error):
        await device.invoke("declare_syringe_contents", {"contents_ml": 20.0})
    assert script.exchanges == []
    assert await device.read("syringe_contents_ml") == level_afterwards


async def test_remainder_of_a_stopped_stroke_resumed_at_the_keypad_is_noticed() -> None:
    """A stopped stroke leaves the program paused, and Start/Stop at the pump resumes it (sec. 6.9)."""
    device, emulator = await connected(initial_contents_ml=0.0)
    # 50 mL at 5 mL/min: 0.6 s at time_scale 1000, still under way when the cancellation comes.
    task = asyncio.ensure_future(device.invoke("withdraw", {"volume_ml": 50.0, "flow_rate_ml_min": 5.0}))
    while emulator.state != "W" and not task.done():
        await asyncio.sleep(0.002)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert emulator.state == "P"
    assert await device.read("syringe_contents_ml") is not None  # counted up to the stop
    assert emulator.receive(b"0RUN\r") == b"\x0200W\x03"  # the key: the rest of the 50 mL
    await at_rest(emulator)
    with pytest.raises(InterlockError, match="used the pump without the driver"):
        await device.invoke("withdraw", {"volume_ml": 1.0, "flow_rate_ml_min": 20.0})
    assert await device.read("syringe_contents_ml") is None


async def test_stroke_does_not_start_while_its_counter_is_not_zero() -> None:
    """A stroke is judged by the pump's counter (F27: 0DIS -> 00SI5.000W0.000ML): RUN waits for zero."""
    device, script = await scripted(
        [*INFUSE_1_ML[:-1], (b"0DIS\r", b"\x0200SI5.000W0.000ML\x03")], initial_contents_ml=5.0
    )
    with pytest.raises(DeviceError, match=r"counter at 5 mL after CLDINF\. RUN was not sent") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert caught.value.hint
    assert await device.read("syringe_contents_ml") == 5.0  # nothing moved


@pytest.mark.parametrize(("status", "word"), [(b"P", "paused"), (b"I", "infusing"), (b"W", "withdrawing")])
async def test_stroke_does_not_start_if_the_pump_is_no_longer_stopped(status: bytes, word: str) -> None:
    """Every reply carries the status (sec. 10.2.4); the last one before RUN must still say stopped.

    RUN on a paused pump would resume whatever was paused (sec. 10.4.2).
    """
    device, script = await scripted(
        [*INFUSE_1_ML[:-1], (b"0DIS\r", b"\x0200" + status + b"I0.000W0.000ML\x03")],
        initial_contents_ml=5.0,
    )
    with pytest.raises(InterlockError, match=f"became {word} while the stroke was being prepared") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)  # RUN was not sent
    assert "declare its contents" in (caught.value.hint or "")
    assert await device.read("syringe_contents_ml") is None  # someone started it: the count is void


@pytest.mark.parametrize(
    ("status", "word"),
    [
        (b"I", "infusing"),
        (b"W", "withdrawing"),
        (b"X", "purging"),
        (b"U", "waiting for its operational trigger"),
    ],
)
async def test_pump_found_running_at_the_start_of_a_stroke_makes_the_fill_level_unknown(
    status: bytes, word: str
) -> None:
    """Sec. 10.2.4: the status in every reply.  A pump that someone else runs is moving the plunger."""
    device, script = await scripted([(b"0\r", b"\x0200" + status + b"\x03")], initial_contents_ml=5.0)
    with pytest.raises(InterlockError, match=f"the pump is {word}; it must be stopped") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)  # nothing else was sent: no STP that nobody asked for, no settings
    assert "declare its contents" in (caught.value.hint or "")
    assert await device.read("syringe_contents_ml") is None


# ---------------------------------------------------------------------------
# "retryable": the same request may succeed unchanged (labmux.errors)


@pytest.mark.parametrize(
    ("after_run", "error", "code", "delivered_ml"),
    [
        # RUN itself stays unanswered: nobody knows whether the pump started.
        (
            [(b"0RUN\r", b""), (b"0STP\r", b"\x0200S\x03"), (b"0DIS\r", b"\x0200SI0.000W0.000ML\x03")],
            CommandTimeoutError,
            "timeout",
            0.0,
        ),
        # A status poll stays unanswered a quarter of the way (F27: 00P after STP while pumping).
        (
            [
                (b"0RUN\r", b"\x0200I\x03"),
                (b"0\r", b""),
                (b"0STP\r", b"\x0200P\x03"),
                (b"0DIS\r", b"\x0200PI0.250W0.000ML\x03"),
            ],
            CommandTimeoutError,
            "timeout",
            0.25,
        ),
        # A poll is answered with something that is not a reply of this protocol.
        (
            [
                (b"0RUN\r", b"\x0200I\x03"),
                (b"0\r", b"\x0200Q\x03"),
                (b"0STP\r", b"\x0200P\x03"),
                (b"0DIS\r", b"\x0200PI0.250W0.000ML\x03"),
            ],
            CommunicationError,
            "communication_error",
            0.25,
        ),
    ],
)
async def test_time_out_or_garbage_after_run_is_not_reported_as_retryable(
    after_run: list[tuple[bytes, bytes]], error: type[CommunicationError], code: str, delivered_ml: float
) -> None:
    """Repeating a stroke that has begun would pump its volume again, on top of what was pumped."""
    device, script = await scripted([*INFUSE_1_ML, *after_run], initial_contents_ml=5.0)
    with pytest.raises(error) as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    told = caught.value.to_dict()
    assert (told["code"], told["retryable"]) == (code, False)
    assert told["details"]["delivered_ml"] == delivered_ml
    assert told["details"]["pump_stopped"] is True
    assert "do not repeat it as it was" in told["hint"]
    assert await device.read("syringe_contents_ml") is None


async def test_time_out_before_run_stays_retryable() -> None:
    """Nothing has moved: the same request may well succeed when the pump answers again."""
    device, script = await scripted([(b"0\r", b"")], initial_contents_ml=5.0)
    with pytest.raises(CommandTimeoutError, match="status query") as caught:
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert caught.value.to_dict()["retryable"] is True
    assert "pump_stopped" not in caught.value.details  # no stroke, no stop
    assert await device.read("syringe_contents_ml") == 5.0


# ---------------------------------------------------------------------------
# settings are written to the pump's non-volatile memory (manual sec. 10.4; F28)

SETS = (b"0DIR", b"0RAT", b"0VOL")


def settings_sent(packets: list[bytes]) -> list[bytes]:
    """The requests among ``packets`` that set direction, rate or volume (a query is the bare command)."""
    return [packet for packet in packets if packet[:4] in SETS and len(packet) > 5]


async def test_unchanged_settings_are_not_sent_again() -> None:
    """F28: "do not re-send unchanged settings in loops because every set is written to
    non-volatile memory" - sec. 10.4: "All data changed from RS-232 is stored in the non-volatile
    memory", and of the rate: "stored in non-volatile memory if the Pumping Program is not operating"."""
    device, emulator = await connected(initial_contents_ml=60.0)
    mark = len(emulator.received)
    await device.invoke("infuse", {"volume_ml": 2.0, "flow_rate_ml_min": 20.0})
    # A fresh phase holds no rate and no volume; its direction is infuse already.
    assert settings_sent(sent_since(emulator, mark)) == [b"0RAT20.00MM\r", b"0VOL2.000\r"]
    for _ in range(3):
        mark = len(emulator.received)
        result = await device.invoke("infuse", {"volume_ml": 2.0, "flow_rate_ml_min": 20.0})
        assert result["delivered_ml"] == 2.0
        sent = sent_since(emulator, mark)
        assert settings_sent(sent) == []
        # ... but asked for, every time, before RUN.
        assert sent[sent.index(b"0CLDINF\r") + 1 : sent.index(b"0RUN\r")] == [
            b"0RAT\r",
            b"0VOL\r",
            b"0DIR\r",
            b"0DIS\r",
        ]
    # Back and forth with the same volume and rate: the direction is all that changes.
    mark = len(emulator.received)
    await device.invoke("withdraw", {"volume_ml": 2.0, "flow_rate_ml_min": 20.0})
    assert settings_sent(sent_since(emulator, mark)) == [b"0DIRWDR\r"]
    mark = len(emulator.received)
    await device.invoke("infuse", {"volume_ml": 3.0, "flow_rate_ml_min": 20.0})
    assert settings_sent(sent_since(emulator, mark)) == [b"0DIRINF\r", b"0VOL3.000\r"]
    assert await device.read("syringe_contents_ml") == 51.0


@pytest.mark.parametrize(
    ("held", "sent_again"),
    [
        # Within the 0.1 % that a read-back may differ by, but not the volume that is wanted.
        ((b"\x0200S60.00MH\x03", b"\x0200S1.001ML\x03", b"\x0200SINF\x03"), b"0VOL1.000\r"),
        # The right number in the wrong unit (sec. 10.4.1: UM, MM, UH, MH).
        ((b"\x0200S60.00MM\x03", b"\x0200S1.000ML\x03", b"\x0200SINF\x03"), b"0RAT60.00MH\r"),
        # "Sticky Direction" (sec. 6.8.1; query response INF, WDR or STK, sec. 10.4.1).
        ((b"\x0200S60.00MH\x03", b"\x0200S1.000ML\x03", b"\x0200SSTK\x03"), b"0DIRINF\r"),
    ],
)
async def test_setting_that_is_not_exactly_the_one_wanted_is_sent(
    held: tuple[bytes, bytes, bytes], sent_again: bytes
) -> None:
    device, script = await scripted(
        [
            *READY,
            (b"0CLDINF\r", b"\x0200S\x03"),
            (b"0RAT\r", held[0]),
            (b"0VOL\r", held[1]),
            (b"0DIR\r", held[2]),
            (sent_again, b"\x0200S\x03"),
            *SAME_AGAIN[1:],  # read back, and the counter
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert result == {"syringe_contents_ml": 4.0, "delivered_ml": 1.0}


async def test_setting_that_does_not_read_back_after_it_was_sent_refuses_the_stroke() -> None:
    device, script = await scripted(
        [
            *READY,
            (b"0CLDINF\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S60.00MH\x03"),
            (b"0VOL\r", b"\x0200S1.000ML\x03"),
            (b"0DIR\r", b"\x0200SWDR\x03"),
            (b"0DIRINF\r", b"\x0200S\x03"),
            (b"0RAT\r", b"\x0200S60.00MH\x03"),
            (b"0VOL\r", b"\x0200S1.000ML\x03"),
            (b"0DIR\r", b"\x0200SWDR\x03"),  # accepted, but the pump still says withdraw
            CLEARED,
        ],
        initial_contents_ml=5.0,
    )
    with pytest.raises(DeviceError, match=r"direction WDR instead of INF\. RUN was not sent"):
        await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert await device.read("syringe_contents_ml") == 5.0


@pytest.mark.parametrize("held_rate", [b"\x0200S1699MH\x03", b"\x0200S1699.MH\x03"])
async def test_rate_of_1000_and_more_left_in_the_pump_is_read_and_replaced(held_rate: bytes) -> None:
    """Sec. 12.7: 1699 mL/hr is the top rate of a B-D 60 mL syringe, and a keypad can leave it in phase 1.

    How the pump prints four digits without a decimal is not documented
    (F27); the driver has to read either form to see that it is not the
    rate it wants.
    """
    device, script = await scripted(
        [
            *READY,
            (b"0CLDINF\r", b"\x0200S\x03"),
            (b"0RAT\r", held_rate),
            (b"0VOL\r", b"\x0200S1.000ML\x03"),
            (b"0DIR\r", b"\x0200SINF\x03"),
            (b"0RAT60.00MH\r", b"\x0200S\x03"),
            *SAME_AGAIN[1:],  # read back, and the counter
            (b"0RUN\r", b"\x0200I\x03"),
            (b"0\r", b"\x0200S\x03"),
            (b"0DIS\r", b"\x0200SI1.000W0.000ML\x03"),
        ],
        initial_contents_ml=5.0,
    )
    result = await device.invoke("infuse", {"volume_ml": 1.0, "flow_rate_ml_min": 1.0})
    assert all_used(script)
    assert result == {"syringe_contents_ml": 4.0, "delivered_ml": 1.0}


def test_d11_every_finding_the_driver_cites_is_a_protocol_note_on_its_page() -> None:
    """A maintainer can look up why the driver does what it does: [F15 (a)] leads to a note."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    source = (root / "src" / "labmux" / "drivers" / "newera.py").read_text(encoding="utf-8")
    page = (root / "docs" / "drivers" / "newera-ne1000.md").read_text(encoding="utf-8")
    cited = set(re.findall(r"\bF[0-9]{2}\b", source))
    noted = set(re.findall(r"^### (F[0-9]{2})$", page, flags=re.MULTILINE))
    assert cited and cited <= noted, sorted(cited - noted)
    assert "docs/drivers/newera-ne1000.md" in source and "## Protocol notes" in page


async def test_db2_the_identity_is_checked_before_anything_is_changed_on_the_pump() -> None:
    """A paused pump that is not the configured one is neither stopped nor reprogrammed (check_identity)."""
    from labmux.errors import IdentityMismatchError

    def real(script: Script, model: str) -> Ne1000SyringePump:
        device = Ne1000SyringePump(
            "pump_1", transport=EmulatedTransport(script), options=OPTIONS, simulated=False
        )
        device.expect_identity = {"model": model}
        return device

    paused = [(b"0\r", b"\x0200P\x03"), (b"0VER\r", b"\x0200SNE1000V3.923\x03")]
    script = Script(list(paused))
    with pytest.raises(IdentityMismatchError):
        await real(script, "NE500").connect()
    assert all_used(script) and script.unexpected == []  # no STP, no DIA, no program was sent
    # The configured pump: its identity first, then STP resets the paused program, then the settings.
    script = Script([*paused, (b"0STP\r", b"\x0200S\x03"), *CONNECT[3:]])
    device = real(script, "NE1000")
    await device.connect()
    assert all_used(script) and script.unexpected == []


def test_g3_what_connecting_does_is_published_before_anyone_connects() -> None:
    effects = Ne1000SyringePump.connect_effects
    assert "cancels a paused program" in effects and "syringe diameter" in effects
    assert pump(Script([])).descriptor().to_dict()["connect_effects"] == effects
