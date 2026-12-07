"""The MT-SICS balance driver, against its emulator.

The byte strings below are copied from the protocol findings (F14 gives the
exchanges as hex) - they are not produced by the driver's or the emulator's
formatting code, so that a future log from a real balance can be compared with
them line by line.  Every reply the driver must cope with is fed to it either by
the emulator in the matching state or, for faults, as literal bytes through
``MtSicsEmulator.fail_next``.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from conftest import Approver, make_lab
from labmux import CallContext, JobState
from labmux.drivers.mettler import MtSicsBalance, MtSicsEmulatedTransport, MtSicsEmulator
from labmux.errors import (
    CommandTimeoutError,
    CommunicationError,
    ConfigurationError,
    DeviceBusyError,
    DeviceError,
    IdentityMismatchError,
    InvalidParametersError,
    NotSupportedError,
    UnknownCommandError,
    UnknownPropertyError,
)
from labmux.model import Maturity
from labmux.testing import check_driver
from labmux.transports import EmulatedTransport, StreamTransport

pytestmark = pytest.mark.anyio

# -- literal bytes from F14 (hex as given there) ---------------------------

AT = bytes.fromhex("40 0D 0A")  # @
I4_B207696838 = bytes.fromhex("49 34 20 41 20 22 42 32 30 37 36 39 36 38 33 38 22 0D 0A")  # I4 A "B207696838"
SI = bytes.fromhex("53 49 0D 0A")
S_D_129_07_G = bytes.fromhex("53 20 44 20 20 20 20 20 31 32 39 2E 30 37 20 67 0D 0A")  # S D     129.07 g
S = bytes.fromhex("53 0D 0A")
S_S_100_00_G = bytes.fromhex("53 20 53 20 20 20 20 20 31 30 30 2E 30 30 20 67 0D 0A")  # S S     100.00 g
S_I = bytes.fromhex("53 20 49 0D 0A")
S_PLUS = bytes.fromhex("53 20 2B 0D 0A")
S_MINUS = bytes.fromhex("53 20 2D 0D 0A")
Z = bytes.fromhex("5A 0D 0A")
Z_A = bytes.fromhex("5A 20 41 0D 0A")
ZI = bytes.fromhex("5A 49 0D 0A")
ZI_D = bytes.fromhex("5A 49 20 44 0D 0A")
T = bytes.fromhex("54 0D 0A")
T_S_100_00_G = bytes.fromhex("54 20 53 20 20 20 20 20 31 30 30 2E 30 30 20 67 0D 0A")  # T S     100.00 g
TA = bytes.fromhex("54 41 0D 0A")
TA_A_100_00_G = bytes.fromhex("54 41 20 41 20 20 20 20 20 31 30 30 2E 30 30 20 67 0D 0A")  # TA A     100.00 g
TA_12_5_G = bytes.fromhex("54 41 20 31 32 2E 35 20 67 0D 0A")  # TA 12.5 g
TAC = bytes.fromhex("54 41 43 0D 0A")
TAC_A = bytes.fromhex("54 41 43 20 41 0D 0A")
I2 = bytes.fromhex("49 32 0D 0A")
I2_WXS205 = b'I2 A "WXS205SDU WXA-Bridge 220.00900 g"\r\n'  # F14 gives this one as text
ES = bytes.fromhex("45 53 0D 0A")

#: What the driver sends while connecting, in order (see MtSicsBalance.on_connect).
CONNECT = [b"SI\r\n", b"I4\r\n", b"I2\r\n", b"I3\r\n", b"I0\r\n"]

FAST = {"immediate_timeout_s": 0.1, "settle_timeout_s": 0.5}


def emulator(**kwargs: Any) -> MtSicsEmulator:
    """A balance with two decimals (as in the F14 examples) whose loads settle at once."""
    return MtSicsEmulator(**{"decimals": 2, "settle_s": 0.0, **kwargs})


def balance(emu: MtSicsEmulator, **options: Any) -> MtSicsBalance:
    return MtSicsBalance("balance_1", transport=MtSicsEmulatedTransport(emu), options={**FAST, **options})


@pytest.fixture
def emu() -> MtSicsEmulator:
    return emulator()


@pytest.fixture
async def bal(emu: MtSicsEmulator) -> AsyncIterator[MtSicsBalance]:
    device = balance(emu)
    await device.connect()
    yield device
    await device.disconnect()


def sent_after(emu: MtSicsEmulator, count: int) -> list[bytes]:
    return emu.received[count:]


async def until_sent(sent: list[bytes], request: bytes, *, after: int = 0) -> None:
    """Wait until ``request`` has gone out (``sent``: what the far end received, in order) after the
    first ``after`` of them."""
    async with asyncio.timeout(10):
        while request not in sent[after:]:
            await asyncio.sleep(0.002)


# -- the exact bytes ---------------------------------------------------------


async def test_connect_sends_exactly_these_lines_and_reads_identity(emu: MtSicsEmulator) -> None:
    emu.fail_next("I4", I4_B207696838)
    emu.fail_next("I2", I2_WXS205)
    device = balance(emu)
    await device.connect()
    assert emu.received == CONNECT
    assert device.identity == {
        "serial": "B207696838",
        "model": "WXS205SDU WXA-Bridge",
        "firmware": "1.00 0.0.0.0.0",
    }
    assert await device.read("capacity_g") == pytest.approx(220.009)
    await device.disconnect()


async def test_immediate_weight_si_s_d_129_07_g(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("SI", S_D_129_07_G)
    assert await bal.invoke("read_weight", {"stable_only": False}) == {"weight_g": 129.07, "is_stable": False}
    assert emu.received[-1] == SI


async def test_stable_weight_s_s_100_00_g(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("S", S_S_100_00_G)
    assert await bal.invoke("read_weight", {}) == {"weight_g": 100.0, "is_stable": True}
    assert emu.received[-1] == S


async def test_zero_z_a(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("Z", Z_A)
    assert await bal.invoke("zero") is None
    assert emu.received[-1] == Z


async def test_tare_t_s_100_00_g(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("T", T_S_100_00_G)
    assert await bal.invoke("tare") is None
    assert emu.received[-1] == T


async def test_tare_weight_ta_a_100_00_g(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("TA", TA_A_100_00_G)
    assert await bal.read("tare_weight_g") == 100.0
    assert emu.received[-1] == TA


async def test_weight_property_sends_si(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("SI", S_D_129_07_G)
    assert await bal.read("weight_g") == 129.07
    emu.fail_next("SI", S_D_129_07_G)
    assert await bal.read("weight_stable") is False
    assert emu.received[-2:] == [SI, SI]


async def test_the_emulator_answers_with_the_documented_bytes() -> None:
    """The emulator, fed the F14 requests, produces the F14 replies byte for byte."""
    emu = emulator(serial="B207696838", balance_type="WXS205SDU WXA-Bridge", capacity_g=220.009, decimals=5)
    assert emu.receive(AT) == I4_B207696838
    assert emu.receive(I2) == I2_WXS205
    emu = emulator()
    emu.place(100.0, settle_s=0.0)
    assert emu.receive(S) == S_S_100_00_G
    emu.place(129.07, settle_s=1e9)
    assert emu.receive(SI) == S_D_129_07_G
    assert emu.receive(ZI) == bytes.fromhex("5A 49 20 2B 0D 0A")  # 129 g is outside the zero range
    emu.place(0.0, settle_s=1e9)
    assert emu.receive(ZI) == ZI_D
    emu.place(0.0, settle_s=0.0)
    assert emu.receive(Z) == Z_A
    emu.place(100.0, settle_s=0.0)
    assert emu.receive(T) == T_S_100_00_G
    assert emu.receive(TA) == TA_A_100_00_G
    assert emu.receive(TA_12_5_G) == b"TA A      12.50 g\r\n"
    assert emu.receive(TAC) == TAC_A
    assert emu.receive(b"XYZ\r\n") == ES
    emu.place(500.0, settle_s=0.0)
    assert emu.receive(S) == S_PLUS
    emu.place(-10.0, settle_s=0.0)
    assert emu.receive(S) == S_MINUS


def test_line_settings_are_declared_for_the_transport() -> None:
    assert MtSicsBalance.transport_defaults == {
        "baudrate": 9600,
        "bytesize": 8,
        "parity": "N",
        "stopbits": 1,
        "xonxoff": False,
        "rtscts": False,
        "write_termination": "\r\n",
        "read_termination": "\r\n",
        "encoding": "ascii",
        "timeout_s": 2.0,
    }
    assert MtSicsBalance.maturity is Maturity.EXPERIMENTAL
    assert "emulator only" in MtSicsBalance("b", transport=MtSicsEmulatedTransport(emulator())).description


# -- every reply the protocol defines ------------------------------------------


@pytest.mark.parametrize(
    ("reply", "error", "code"),
    [
        (S_PLUS, DeviceError, "S +"),
        (S_MINUS, DeviceError, "S -"),
        (b"S M     0.0012 g\r\n", DeviceError, "S M"),  # MA series: below minimum weight
        (b"S N     0.0012 g\r\n", DeviceError, "S N"),
        (b"S L\r\n", DeviceError, "S L"),
        (ES, NotSupportedError, None),
        (b"ET\r\n", CommunicationError, None),
        (b"EL\r\n", DeviceError, "EL"),
    ],
)
async def test_error_replies_to_a_weight_request_are_errors_never_numbers(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, error: type[Exception], code: str | None
) -> None:
    emu.fail_next("SI", reply)
    with pytest.raises(error) as info:
        await bal.invoke("read_weight", {"stable_only": False})
    assert type(info.value) is error
    assert info.value.hint  # type: ignore[attr-defined]
    if code is not None:
        assert info.value.details["device_code"] == code  # type: ignore[attr-defined]


async def test_busy_reply_to_an_immediate_read_is_retryable(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("SI", S_I)
    with pytest.raises(DeviceBusyError) as info:
        await bal.read("weight_g")
    assert info.value.retryable


async def test_overload_from_the_load_on_the_pan(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.place(250.0)
    with pytest.raises(DeviceError, match="overloaded"):
        await bal.invoke("read_weight", {})
    emu.place(-10.0)
    with pytest.raises(DeviceError, match="underload"):
        await bal.read("weight_g")


async def test_hardware_fault_instead_of_a_weight(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("S", b"S S Error 10b\r\n")
    with pytest.raises(DeviceError, match="EEPROM") as info:
        await bal.invoke("read_weight", {})
    assert "person at the balance" in (info.value.hint or "")


async def test_balance_gives_up_on_stability_s_i(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("S", S_I)
    with pytest.raises(CommandTimeoutError) as info:
        await bal.invoke("read_weight", {})
    assert "stable_only=false" in (info.value.hint or "")
    assert info.value.details["device_code"] == "S I"


async def test_balance_own_stability_limit_through_the_model() -> None:
    emu = emulator(stability_timeout_s=0.05)
    device = balance(emu)
    await device.connect()
    emu.place(10.0, settle_s=100.0)
    with pytest.raises(CommandTimeoutError, match="gave up"):
        await device.invoke("read_weight", {"timeout_s": 2})
    await device.disconnect()


@pytest.mark.parametrize(
    ("reply", "error", "text"),
    [
        (b"T +\r\n", DeviceError, "taring range"),
        (b"T -\r\n", DeviceError, "taring range"),
        (b"T I\r\n", DeviceBusyError, "at present"),
        (b"T L\r\n", DeviceError, "logical error"),
        (b"T D     100.00 g\r\n", DeviceError, "does not expect"),
        (b"T S     100.00\r\n", CommunicationError, "form"),
        (ES, NotSupportedError, "ES"),
        (b"EL\r\n", DeviceError, "EL"),
    ],
)
async def test_tare_error_replies(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, error: type[Exception], text: str
) -> None:
    emu.fail_next("T", reply)
    with pytest.raises(error, match=text):
        await bal.invoke("tare")


@pytest.mark.parametrize(
    ("reply", "error", "text"),
    [
        (b"Z +\r\n", DeviceError, "zero-setting range"),
        (b"Z -\r\n", DeviceError, "zero-setting range"),
        (b"Z I\r\n", DeviceBusyError, "at present"),
        (b"Z L\r\n", DeviceError, "logical error"),
        (b"Z A 1\r\n", DeviceError, "does not expect"),
        (ES, NotSupportedError, "ES"),
    ],
)
async def test_zero_error_replies(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, error: type[Exception], text: str
) -> None:
    emu.fail_next("Z", reply)
    with pytest.raises(error, match=text):
        await bal.invoke("zero")


async def test_tare_and_zero_through_the_model(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.place(30.0)
    await bal.invoke("tare")
    assert await bal.read("tare_weight_g") == 30.0
    emu.place(42.5)
    assert await bal.invoke("read_weight", {}) == {"weight_g": 12.5, "is_stable": True}
    with pytest.raises(DeviceError, match="zero-setting range"):  # 42.5 g is far outside +/-2 % of 220 g
        await bal.invoke("zero")
    emu.place(1.0)
    await bal.invoke("zero")
    assert await bal.read("weight_g") == 0.0


async def test_tare_waits_for_stability_with_the_long_time_limit() -> None:
    emu = emulator()
    device = balance(emu, settle_timeout_s=2.0)
    await device.connect()
    emu.place(30.0, settle_s=0.1)
    started = time.monotonic()
    await device.invoke("tare")
    assert time.monotonic() - started >= 0.09  # longer than an immediate command's limit would allow
    assert await device.read("tare_weight_g") == 30.0
    await device.disconnect()


# -- replies that must not be believed -----------------------------------------------


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (b"S S 12.3.4 g\r\n", CommunicationError),  # not a number
        (b"S S        nan g\r\n", CommunicationError),  # float() would accept it
        (b"S S      1e+02 g\r\n", CommunicationError),  # nor exponents
        (b"S S\r\n", CommunicationError),  # cut short, then terminated
        (b"S S     100.00\r\n", CommunicationError),  # unit missing
        (b"S S     100.00 g extra\r\n", CommunicationError),
        (b"S\r\n", CommunicationError),  # no status
        (b"S X     100.00 g\r\n", CommunicationError),  # unknown status
        (b'S S "100.00" g\r\n', CommunicationError),
        (b"hello world\r\n", CommunicationError),
        (b"\r\n", CommunicationError),
        (b"S S     100.00 \xb5g\r\n", CommunicationError),  # not ASCII
        (b"S S     100.00 lb\r\n", DeviceError),  # a unit the driver does not convert
    ],
)
async def test_malformed_replies_are_errors_with_hints(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, error: type[Exception]
) -> None:
    emu.fail_next("SI", reply)
    with pytest.raises(error) as info:
        await bal.read("weight_g")
    assert type(info.value) is error
    assert info.value.hint  # type: ignore[attr-defined]
    emu.place(5.0)
    assert await bal.read("weight_g") == 5.0  # and the line recovers


@pytest.mark.parametrize("foreign", [TA_A_100_00_G, I4_B207696838, b'I0 A 1 "TI"\r\n'])
async def test_a_reply_to_another_command_is_discarded_and_fails(
    bal: MtSicsBalance, emu: MtSicsEmulator, foreign: bytes
) -> None:
    emu.fail_next("SI", foreign)
    with pytest.raises(CommunicationError, match="belongs to another command"):
        await bal.invoke("read_weight", {"stable_only": False})
    emu.place(5.0)
    assert await bal.invoke("read_weight", {"stable_only": False}) == {"weight_g": 5.0, "is_stable": True}


async def test_mt_sics_has_no_addresses_so_another_device_shows_up_as_a_foreign_id(
    bal: MtSicsBalance, emu: MtSicsEmulator
) -> None:
    """MT-SICS has no device address [F10]; a stray line from elsewhere is caught by its ID."""
    emu.fail_next("TA", b"01 A\r\n")
    with pytest.raises(CommunicationError, match="not an MT-SICS reply"):
        await bal.read("tare_weight_g")


async def test_a_reply_cut_short_times_out_and_the_line_recovers(
    bal: MtSicsBalance, emu: MtSicsEmulator
) -> None:
    emu.fail_next("SI", b"S S     10")  # no CR LF: the rest never comes
    with pytest.raises(CommandTimeoutError):
        await bal.read("weight_g")
    emu.place(7.0)
    assert await bal.read("weight_g") == 7.0


async def test_no_reply_at_all_is_a_timeout(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("TA", None)
    started = time.monotonic()
    with pytest.raises(CommandTimeoutError) as info:
        await bal.read("tare_weight_g")
    assert time.monotonic() - started < 1.0
    assert info.value.retryable
    assert info.value.hint


async def test_quoted_identity_fields_are_required() -> None:
    emu = emulator()
    emu.fail_next("I4", b"I4 A B207696838\r\n")
    with pytest.raises(CommunicationError, match="I4"):
        await balance(emu).connect()


async def test_a_broken_command_list_fails_the_connection() -> None:
    emu = emulator()
    emu.fail_next("I0", b'I0 B 0 "I0"\r\nI0 B zero "S"\r\nI0 A 0 "SI"\r\n')
    with pytest.raises(CommunicationError, match="command list"):
        await balance(emu).connect()


# -- late replies, timeouts and cancellation ---------------------------------------------


async def test_a_late_reply_after_a_timeout_is_not_taken_for_the_next_answer() -> None:
    emu = emulator()
    device = balance(emu, settle_timeout_s=2.0)
    await device.connect()
    emu.place(50.0, settle_s=0.15)  # the balance will answer S only once this has settled
    with pytest.raises(CommandTimeoutError, match="within 0.05 s") as info:
        await device.invoke("read_weight", {"timeout_s": 0.05})
    assert "stable_only=false" in (info.value.hint or "")
    count = len(emu.received)
    # The late 'S S 50.00 g' arrives ~0.1 s from now.  Meanwhile the load changes;
    # the next reading must report the new load, not the late reply.
    emu.place(70.0, settle_s=0.0)
    assert await device.invoke("read_weight", {"stable_only": False}) == {"weight_g": 70.0, "is_stable": True}
    # The driver waited for the late reply before sending SI, so the balance never saw
    # a command while it was busy (it would have answered 'S I').
    assert sent_after(emu, count) == [SI]
    await device.disconnect()


async def test_cancelling_a_stable_read_leaves_the_line_usable() -> None:
    emu = emulator()
    device = balance(emu, settle_timeout_s=2.0)
    await device.connect()
    emu.place(50.0, settle_s=1.0)  # still settling when the read is cancelled, on a busy computer too
    count = len(emu.received)
    task = asyncio.ensure_future(device.invoke("read_weight", {"timeout_s": 5}))
    await until_sent(emu.received, S, after=count)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    emu.place(80.0, settle_s=0.0)
    assert await device.read("weight_g") == 80.0
    await device.disconnect()


async def test_a_reply_that_never_comes_delays_the_next_command_only_boundedly() -> None:
    emu = emulator()
    device = balance(emu, settle_timeout_s=1.0)
    await device.connect()
    emu.fail_next("S", None)
    started = time.monotonic()
    with pytest.raises(CommandTimeoutError):
        await device.invoke("read_weight", {"timeout_s": 0.05})
    emu.place(3.0)
    assert await device.read("weight_g") == 3.0
    # Delayed by the settle limit after 'S' went out (less at most a timer tick), and then no longer.
    assert 0.9 <= time.monotonic() - started < device.options.settle_timeout_s + 2.0
    await device.disconnect()


async def test_stop_sends_nothing_and_never_sends_reset(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    count = len(emu.received)
    await bal.stop()
    await bal.stop()
    assert sent_after(emu, count) == []
    await bal.invoke("tare")
    await bal.invoke("zero")
    await bal.invoke("read_weight", {})
    assert AT not in emu.received


# -- the emulator's switches for disputed behaviour (F15, F16) -------------------------


@pytest.mark.parametrize("clears", [False, True])
async def test_reset_and_tare_either_reading(clears: bool) -> None:
    """Whether '@' clears the tare is disputed [F15 a]; the driver never sends '@' and reports what the balance says."""
    emu = emulator(at_clears_tare=clears)
    device = balance(emu)
    await device.connect()
    emu.place(20.0)
    await device.invoke("tare")
    assert emu.receive(AT) == b'I4 A "0123456789"\r\n'  # an operator or other software resets the balance
    assert await device.read("tare_weight_g") == (0.0 if clears else 20.0)
    await device.disconnect()


@pytest.mark.parametrize("bare", [False, True])
@pytest.mark.parametrize("level1", [True, False])
async def test_command_list_either_ending(bare: bool, level1: bool) -> None:
    """The last I0 line may or may not carry data [F15 b]; level 1 may be missing [F10]."""
    emu = emulator(bare_final_i0=bare, level1=level1)
    device = balance(emu)
    await device.connect()
    count = len(emu.received)
    if level1:
        await device.invoke("tare")
        assert sent_after(emu, count) == [T]
    else:
        with pytest.raises(NotSupportedError, match="I0 list"):
            await device.invoke("tare")
        with pytest.raises(NotSupportedError):
            await device.read("tare_weight_g")
        assert sent_after(emu, count) == []  # nothing the balance does not offer is sent
    await device.disconnect()


async def test_without_a_command_list_the_balance_decides() -> None:
    emu = emulator(level1=False)
    emu.fail_next("I0", ES)
    device = balance(emu)
    await device.connect()
    with pytest.raises(NotSupportedError, match="answered ES"):
        await device.invoke("tare")
    assert emu.received[-1] == T
    await device.disconnect()


async def test_handshake_bytes_in_replies_are_ignored() -> None:
    """XON/XOFF is the factory handshake on some models [F10, F15 c]."""
    emu = emulator(xonxoff_noise=True)
    device = balance(emu)
    await device.connect()
    emu.place(12.34)
    assert await device.invoke("read_weight", {}) == {"weight_g": 12.34, "is_stable": True}
    assert device.identity["serial"] == "0123456789"
    await device.disconnect()


@pytest.mark.parametrize("clears", [True, False])
async def test_zero_and_tare_memory_either_reading(clears: bool) -> None:
    """Whether zeroing clears the tare is a guess [F15 e]; the driver reads TA rather than assume."""
    emu = emulator(zero_clears_tare=clears)
    device = balance(emu)
    await device.connect()
    emu.place(2.0)
    await device.invoke("tare")
    await device.invoke("zero")
    assert await device.read("tare_weight_g") == (0.0 if clears else 2.0)
    await device.disconnect()


@pytest.mark.parametrize(("fraction", "refused"), [(0.02, True), (0.1, False)])
async def test_zero_range_either_size(fraction: float, refused: bool) -> None:
    """The size of the zero-setting range is model dependent [F15 f]."""
    emu = emulator(zero_range_fraction=fraction)
    device = balance(emu)
    await device.connect()
    emu.place(10.0)
    if refused:
        with pytest.raises(DeviceError, match="zero-setting range"):
            await device.invoke("zero")
    else:
        await device.invoke("zero")
    await device.disconnect()


async def test_unsolicited_power_on_line_is_tolerated_while_connecting() -> None:
    """Some balances may send 'I4 A' unasked after power-on [F15 g]."""
    emu = emulator(power_on_line=True)
    device = balance(emu)
    await device.connect()
    assert device.identity["serial"] == "0123456789"
    await device.disconnect()


async def test_a_running_stream_is_ended_while_connecting() -> None:
    """Other software may have left SIR running; SI ends it [F15]."""
    emu = emulator(streaming=True)
    device = balance(emu)
    await device.connect()
    emu.place(9.0)
    assert await device.read("weight_g") == 9.0
    await device.disconnect()


async def test_padded_unit_field() -> None:
    """The width of the unit field is not documented [F15 d]."""
    emu = emulator(unit_width=5)
    device = balance(emu)
    await device.connect()
    emu.place(1.5)
    assert await device.read("weight_g") == 1.5
    await device.disconnect()


@pytest.mark.parametrize(("unit", "load_g", "decimals"), [("mg", 0.0125, 1), ("kg", 1234.5, 4)])
async def test_weights_are_converted_to_grams(unit: str, load_g: float, decimals: int) -> None:
    emu = emulator(unit=unit, decimals=decimals, capacity_g=6000.0)
    device = balance(emu)
    await device.connect()
    emu.place(load_g)
    assert await device.read("weight_g") == pytest.approx(load_g)
    assert await device.read("capacity_g") == pytest.approx(6000.0)
    await device.disconnect()


async def test_emulator_refuses_bad_parameters_and_busy_commands() -> None:
    emu = emulator()
    assert emu.receive(b"S 5\r\n") == b"S L\r\n"
    assert emu.receive(b"TA 1e3 g\r\n") == b"TA L\r\n"
    assert emu.receive(b"TA 12.5 lb\r\n") == b"TA L\r\n"
    assert emu.receive(b"S\xff\r\n") == b"ET\r\n"
    emu.place(5.0, settle_s=1e9)
    assert emu.receive(S) == b""  # waiting for stability
    assert emu.receive(SI) == S_I  # busy with S
    assert emu.receive(AT) == b'I4 A "0123456789"\r\n'  # @ is always executed, and cancels S
    assert emu.receive(SI) == b"S D       5.00 g\r\n"


async def test_plain_emulated_transport_also_works() -> None:
    emu = emulator()
    device = MtSicsBalance(
        "balance_1",
        transport=EmulatedTransport(emu, write_termination="\r\n", read_termination="\r\n"),
        options=FAST,
    )
    await device.connect()
    emu.place(4.0)
    assert await device.invoke("read_weight", {}) == {"weight_g": 4.0, "is_stable": True}
    await device.disconnect()


# -- options, identity, properties --------------------------------------------------------


async def test_readability_only_from_the_options() -> None:
    plain = balance(emulator())
    assert "readability_g" not in plain.properties
    configured = balance(emulator(), readability_g=0.0001, capacity_g=210.0)
    await configured.connect()
    assert await configured.read("readability_g") == 0.0001
    assert await configured.read("capacity_g") == 210.0  # the data plate wins over I2
    await configured.disconnect()


async def test_capacity_unknown_without_options_when_i2_does_not_say() -> None:
    emu = emulator()
    emu.fail_next("I2", b'I2 A "Some Balance"\r\n')
    device = balance(emu)
    await device.connect()
    assert device.identity["model"] == "Some Balance"
    with pytest.raises(NotSupportedError) as info:
        await device.read("capacity_g")
    assert "capacity_g" in (info.value.hint or "")
    await device.disconnect()


def test_unknown_options_are_refused() -> None:
    with pytest.raises(ConfigurationError):
        balance(emulator(), address=3)
    with pytest.raises(ConfigurationError):
        balance(emulator(), immediate_timeout_s=0)


async def test_serial_number_can_be_pinned() -> None:
    emu = emulator(serial="B207696838")
    device = MtSicsBalance("balance_1", transport=MtSicsEmulatedTransport(emu), options=FAST, simulated=False)
    device.expect_identity = {"serial": "B2076968*"}
    await device.connect()
    await device.disconnect()
    device.expect_identity = {"serial": "B999*"}
    with pytest.raises(IdentityMismatchError):
        await device.connect()


# -- through a Lab, and the conformance kit -----------------------------------------


async def test_through_a_lab_with_approval_and_audit_trail(ctx: CallContext, approver: Approver) -> None:
    emu = emulator()
    lab = make_lab()
    # Built as a real device (simulated=False): an experimental driver is supervised only on real
    # instruments, and an emulated transport would otherwise mark the balance as simulated.
    device = MtSicsBalance("balance_1", transport=MtSicsEmulatedTransport(emu), options=FAST, simulated=False)
    lab.add_device(device)
    async with lab:
        emu.place(25.0)
        # Taring acts on the balance; with an experimental driver even that is put to a human.
        job = await lab.execute("balance_1", "tare", ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert [r.items[0].command for r in approver.requests] == ["tare"]
        emu.place(37.5)
        job = await lab.execute("balance_1", "read_weight", {"timeout_s": 5}, ctx=ctx)
        assert job.state is JobState.SUCCEEDED
        assert job.result == {"weight_g": 12.5, "is_stable": True}
        readings = await lab.read("balance_1", ["weight_g", "tare_weight_g"])
        assert readings["weight_g"]["value"] == 12.5
        assert readings["tare_weight_g"] == {"value": 25.0, "unit": "g"}
        emu.place(500.0)
        job = await lab.execute("balance_1", "read_weight", {}, ctx=ctx)
        assert job.state is JobState.FAILED
        assert job.error is not None and job.error["code"] == "device_error"
        assert job.error["details"]["device_code"] == "S +"
        events = [r["event"] for r in lab.audit.recent(500) if r.get("device") == "balance_1"]
        assert events.count("command.succeeded") == 2
        assert "command.failed" in events


async def test_cancelling_a_job_through_the_lab() -> None:
    emu = emulator()
    lab = make_lab()
    lab.add_device(balance(emu, settle_timeout_s=2.0))
    async with lab:
        emu.place(10.0, settle_s=1.0)  # still settling when the job is cancelled
        count = len(emu.received)
        job = await lab.submit("balance_1", "read_weight", {"timeout_s": 10})
        await until_sent(emu.received, S, after=count)
        await lab.cancel(job.id)
        await job.wait(2)
        assert job.state is JobState.CANCELLED
        emu.place(11.0, settle_s=0.0)
        job = await lab.execute("balance_1", "read_weight", {"stable_only": False})
        assert job.result == {"weight_g": 11.0, "is_stable": True}
        assert AT not in emu.received


async def test_conformance() -> None:
    report = await check_driver(MtSicsBalance, exercise={"tare": {}, "zero": {}})
    assert report.ok, report.summary()
    assert set(report.exercised) >= {"read_weight", "tare", "zero"}
    assert report.not_exercised == []


# =============================================================================
# Regression tests from the protocol review.
#
# The expected bytes below come from the findings (F10-F16) and from the test
# fixtures and documents the findings cite - not from the emulator's formatting.
# They reach the driver either as raw bytes through MtSicsEmulator.fail_next or
# from ScriptedLine, which has no model of a balance and no code in common with
# the driver or its emulator.
# =============================================================================

I3_WXS205 = b'I3 A "1.10 18.6.4.1361.772"\r\n'  # F12, from the WXS205SDU
#: A command list that ends in a line with data, as the WXS205SDU sends it [F12] (11 of its 62 lines).
I0_WXS205 = (
    b'I0 B 0 "I0"\r\nI0 B 0 "I2"\r\nI0 B 0 "I3"\r\nI0 B 0 "I4"\r\nI0 B 0 "S"\r\nI0 B 0 "SI"\r\n'
    b'I0 B 0 "Z"\r\nI0 B 0 "@"\r\nI0 B 1 "T"\r\nI0 B 1 "TA"\r\nI0 A 1 "TI"\r\n'
)
#: The I0 fixture of Atlantis-Software mt-sics (test/sics0Test.js): bare final line [F15 b], no T.
I0_ATLANTIS = b'I0 B 0 "I0"\r\nI0 B 1 "D"\r\nI0 B 3 "CLR"\r\nI0 A\r\n'

#: One answer of the far end: (seconds after the command arrived, bytes then on the wire).
Answer = list[tuple[float, bytes]]

NEVER: Answer = []


def now(*data: bytes) -> Answer:
    """An answer that is on the wire at once."""
    return [(0.0, b"".join(data))]


class ScriptedLine(StreamTransport):
    """The balance's end of the wire as a script of literal bytes, with real delays.

    ``script`` maps a command (without CR LF) to its successive answers; the
    last one repeats.  The bytes of an answer are on the wire when their delay
    has passed, whether or not anyone is reading - so a reply can come late, in
    pieces, twice or never, which ``fail_next`` cannot do.  A command the
    script does not know is answered ``ES`` [F13].
    """

    simulated = True

    def __init__(self, script: dict[bytes, list[Answer]]) -> None:
        super().__init__(write_termination="\r\n", read_termination="\r\n")
        self.script = script
        #: Every complete command line the driver wrote, CR LF included.
        self.sent: list[bytes] = []
        #: Set to make every further read fail, as a port does whose adapter was pulled out.
        self.broken: OSError | None = None
        self._written = b""
        self._buffer = bytearray()
        self._arrived = asyncio.Event()
        self._timers: list[asyncio.TimerHandle] = []

    async def _open(self) -> None:
        self._buffer.clear()

    async def _close(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()

    def _deliver(self, data: bytes) -> None:
        self._buffer += data
        self._arrived.set()

    async def _write(self, data: bytes) -> None:
        self._written += data
        while b"\r\n" in self._written:
            command, self._written = self._written.split(b"\r\n", 1)
            self.sent.append(command + b"\r\n")
            answers = self.script.get(command, [now(ES)])
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            for delay_s, reply in answer:
                if delay_s <= 0:
                    self._deliver(reply)
                else:
                    loop = asyncio.get_running_loop()
                    self._timers.append(loop.call_later(delay_s, self._deliver, reply))

    async def _read_until(self, terminator: bytes) -> bytes:
        while True:
            if self.broken is not None:
                raise self.broken
            end = self._buffer.find(terminator)
            if end >= 0:
                end += len(terminator)
                data = bytes(self._buffer[:end])
                del self._buffer[:end]
                return data
            self._arrived.clear()
            await self._arrived.wait()

    async def _read_exactly(self, count: int) -> bytes:
        while len(self._buffer) < count:
            self._arrived.clear()
            await self._arrived.wait()
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    async def _discard_input(self) -> None:
        self._buffer.clear()


def wxs205(changes: dict[bytes, list[Answer]] | None = None) -> ScriptedLine:
    """A line that answers as the findings quote a WXS205SDU [F12, F14], except for ``changes``."""
    script: dict[bytes, list[Answer]] = {
        b"SI": [now(S_S_100_00_G)],
        b"S": [now(S_S_100_00_G)],
        b"Z": [now(Z_A)],
        b"T": [now(T_S_100_00_G)],
        b"TA": [now(TA_A_100_00_G)],
        b"I4": [now(I4_B207696838)],
        b"I2": [now(I2_WXS205)],
        b"I3": [now(I3_WXS205)],
        b"I0": [now(I0_WXS205)],
    }
    script.update(changes or {})
    return ScriptedLine(script)


def on(line: ScriptedLine, **options: Any) -> MtSicsBalance:
    return MtSicsBalance("balance_1", transport=line, options={**FAST, **options})


# -- numbers ---------------------------------------------------------------------

NINES = b"9" * 400  # float() makes infinity of this, and infinity leaves labmux as JSON null


@pytest.mark.parametrize(
    ("command", "reply", "prop"),
    [
        ("SI", b"S S " + NINES + b" g\r\n", "weight_g"),
        ("SI", b"S D " + NINES + b" g\r\n", "weight_stable"),
        ("TA", b"TA A " + NINES + b" g\r\n", "tare_weight_g"),
    ],
)
async def test_a_run_of_digits_is_an_error_never_a_null_reading(
    bal: MtSicsBalance, emu: MtSicsEmulator, command: str, reply: bytes, prop: str
) -> None:
    emu.fail_next(command, reply)
    with pytest.raises(CommunicationError, match="no readable weight"):
        await bal.read(prop)


async def test_a_run_of_digits_fails_the_stable_read(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    emu.fail_next("S", b"S S " + NINES + b" g\r\n")
    with pytest.raises(CommunicationError, match="no readable weight"):
        await bal.invoke("read_weight", {})


async def test_values_wider_than_the_documented_ten_characters(
    bal: MtSicsBalance, emu: MtSicsEmulator
) -> None:
    """F11 gives the value 10 characters; what a balance does with more is not documented."""
    emu.fail_next("SI", b"S S 64000.00000 g\r\n")  # 11 characters: read
    assert await bal.read("weight_g") == 64000.0
    emu.fail_next("SI", b"S S 1234567890.12345 g\r\n")  # 16: no balance weighs that, so it is noise
    with pytest.raises(CommunicationError, match="no readable weight"):
        await bal.read("weight_g")


@pytest.mark.parametrize(
    "text",
    [
        b"WXS205SDU WXA-Bridge " + NINES + b" g",
        b"WXS205SDU WXA-Bridge 0.00000 g",
        b"WXS205SDU WXA-Bridge -220.00900 g",
    ],
)
async def test_an_implausible_capacity_in_i2_is_unknown_not_reported(text: bytes) -> None:
    emu = emulator()
    emu.fail_next("I2", b'I2 A "' + text + b'"\r\n')
    device = balance(emu)
    await device.connect()
    with pytest.raises(NotSupportedError) as info:
        await device.read("capacity_g")
    assert "capacity_g" in (info.value.hint or "")
    await device.disconnect()


@pytest.mark.parametrize(
    ("reply", "grams"),
    [
        (b"S S        8.2 mg\r\n", 0.0082),  # float("8.2") * 0.001 is 0.008199999999999999
        (b"S S      1.005 kg\r\n", 1005.0),  # float("1.005") * 1000 is 1004.9999999999999
        (b"S S   1234.567 mg\r\n", 1.234567),
        (b"S S    -0.0082 g\r\n", -0.0082),  # a negative stable value, as in janelia's example
        (b"S S     100.0  g\r\n", 100.0),  # DeltaRange: "the last decimal is a space" [F11]
    ],
)
async def test_weights_are_converted_without_rounding_noise(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, grams: float
) -> None:
    emu.fail_next("SI", reply)
    assert await bal.read("weight_g") == grams  # exactly what the balance said, so no approx()


async def test_a_rounded_small_negative_value_reads_as_plain_zero(
    bal: MtSicsBalance, emu: MtSicsEmulator
) -> None:
    emu.fail_next("SI", b"S S      -0.00 g\r\n")
    weight = await bal.read("weight_g")
    assert weight == 0.0
    assert math.copysign(1.0, weight) == 1.0  # not -0.0


@pytest.mark.parametrize(
    "reply",
    [
        b"S S     100.00 g\x00\r\n",  # was reported as a unit 'g\x00' the operator should change
        b"S\tS\t100.00\tg\r\n",
        b"S S     100.00\rg\r\n",
        b"S S     100.00 g\x7f\r\n",
    ],
)
async def test_control_characters_make_a_line_noise_not_a_unit(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes
) -> None:
    emu.fail_next("SI", reply)
    with pytest.raises(CommunicationError, match="control characters") as info:
        await bal.read("weight_g")
    assert type(info.value) is CommunicationError


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (
            b"S S -   0.0082 g\r\n",
            CommunicationError,
        ),  # the sign belongs "directly in front of the first digit" [F11]
        (b"S S     1 00.00 g\r\n", CommunicationError),  # a space inside the value
        (b"S S     100,00 g\r\n", CommunicationError),  # a decimal comma
        (b"S S     100.00 G\r\n", DeviceError),  # "units keep their exact case: g, kg, mg" [F10]
        (b"S S     100.00 MG\r\n", DeviceError),
        (b"S S     100.00 Kg\r\n", DeviceError),
    ],
)
async def test_signs_decimal_points_and_unit_case_are_taken_literally(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, error: type[Exception]
) -> None:
    """A sign dropped or a unit guessed would be a wrong number, so neither is repaired."""
    emu.fail_next("SI", reply)
    with pytest.raises(error) as info:
        await bal.read("weight_g")
    assert type(info.value) is error


# -- statuses the protocol defines ---------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "error", "text"),
    [(b"TA I\r\n", DeviceBusyError, "at present"), (b"TA L\r\n", DeviceError, "logical error")],
)
async def test_tare_weight_query_error_replies(
    bal: MtSicsBalance, emu: MtSicsEmulator, reply: bytes, error: type[Exception], text: str
) -> None:
    """'TA I' and 'TA L' are replies the protocol defines [F12, F13], not garbage."""
    emu.fail_next("TA", reply)
    with pytest.raises(error, match=text) as info:
        await bal.read("tare_weight_g")
    assert type(info.value) is error


async def test_tare_succeeds_whatever_unit_the_balance_reports(
    bal: MtSicsBalance, emu: MtSicsEmulator
) -> None:
    """'T S <tare value> <unit>' says the balance has tared [F12]; the value is not used."""
    emu.fail_next("T", b"T S     500.00 ct\r\n")
    assert await bal.invoke("tare") is None


@pytest.mark.parametrize(
    ("command", "reply", "meaning"),
    [
        # padded as PyLabRobot's protocol.md gives it; code 3, raised by the terminal [F11]
        ("read_weight", b"S S    Error 3t\r\n", "checksum error, raised by the terminal"),
        # by analogy: T S carries a weight value too
        ("tare", b"T S Error 10b\r\n", "EEPROM error, raised by the weighing electronics"),
    ],
)
async def test_hardware_fault_in_place_of_a_value(
    bal: MtSicsBalance, emu: MtSicsEmulator, command: str, reply: bytes, meaning: str
) -> None:
    emu.fail_next(reply[:1].decode(), reply)
    with pytest.raises(DeviceError, match=meaning) as info:
        await bal.invoke(command)
    assert "person at the balance" in (info.value.hint or "")


@pytest.mark.parametrize("command", ["I4", "I2", "I0"])
async def test_a_busy_reply_while_connecting_is_reported_as_busy(command: str) -> None:
    """'I0 I', 'I2 I', 'I4 I' (fixtures of Atlantis-Software mt-sics): understood, not executable now."""
    emu = emulator()
    emu.fail_next(command, f"{command} I\r\n".encode())
    with pytest.raises(DeviceBusyError, match="at present") as info:
        await balance(emu).connect()
    assert info.value.details["device_code"] == f"{command} I"


# -- connecting, against literal bytes -------------------------------------------------


async def test_connect_reads_the_fixtures_of_another_driver() -> None:
    """A capacity in kg, a type with a space, a bare final 'I0 A', and no T in the list."""
    line = wxs205(
        {
            b"I4": [now(b'I4 A "1234567"\r\n')],
            b"I2": [now(b'I2 A "ICS469 OU 60.18 kg"\r\n')],
            b"I0": [now(I0_ATLANTIS)],
        }
    )
    device = on(line)
    await device.connect()
    assert line.sent == CONNECT
    assert device.identity == {"serial": "1234567", "model": "ICS469 OU", "firmware": "1.10 18.6.4.1361.772"}
    assert await device.read("capacity_g") == 60180.0
    with pytest.raises(NotSupportedError, match="I0 list"):
        await device.invoke("tare")
    with pytest.raises(NotSupportedError, match="I0 list"):
        await device.read("tare_weight_g")
    assert line.sent == CONNECT  # nothing the balance does not list was sent
    await device.disconnect()


async def test_i2_type_and_capacity_are_split_from_the_right() -> None:
    line = wxs205({b"I2": [now(b'I2 A "XS204 Excellence 220.0090 g"\r\n')]})  # janelia's example
    device = on(line)
    await device.connect()
    assert device.identity["model"] == "XS204 Excellence"
    assert await device.read("capacity_g") == 220.009
    await device.disconnect()


async def test_a_long_command_list_gets_the_time_limit_per_line() -> None:
    """A list line takes about 15 ms at 9600 baud: the 62 lines of a WXS205SDU [F10] take 0.9 s, the
    194 commands of the whole command set 2.8 s - more than the 2 s of an immediate command [F15].
    Here in proportion: the list takes two and a half times the limit, each line 15 ms of it - a
    twentieth, so that lines bunched together by a timer that fires tens of milliseconds late still
    come well within it."""
    lines = [b'I0 B 0 "I%d"\r\n' % number for number in range(49)] + [b'I0 A 1 "T"\r\n']
    line = wxs205({b"I0": [[(0.015 * index, text) for index, text in enumerate(lines)]]})
    device = on(line, immediate_timeout_s=0.3)
    await device.connect()
    await device.invoke("tare")  # T was the last line of the list
    assert line.sent[-1] == T
    await device.disconnect()


async def test_a_command_list_that_never_ends_fails_the_connection() -> None:
    line = wxs205({b"I0": [now(b'I0 B 0 "S"\r\n' * 1001)]})
    with pytest.raises(CommunicationError, match="did not end after 1000 lines"):
        await on(line).connect()


async def test_a_command_list_cut_short_times_out_and_says_so() -> None:
    line = wxs205({b"I0": [now(b'I0 B 0 "I0"\r\nI0 B 0 "S"\r\n')]})
    with pytest.raises(CommandTimeoutError, match=r"still incomplete after 2 line\(s\)"):
        await on(line).connect()


async def test_a_command_list_that_dribbles_on_is_given_up_too() -> None:
    """Every line comes within the limit for a line - but the list as a whole has a limit as well."""
    dribble = [(0.005 * index, b'I0 B 0 "S"\r\n') for index in range(200)]  # a second of it
    line = wxs205({b"I0": [dribble]})
    device = on(line, immediate_timeout_s=0.02)
    started = time.monotonic()
    with pytest.raises(CommandTimeoutError, match="still incomplete after"):
        await device.connect()
    assert time.monotonic() - started < 0.6  # ten times the limit for a line, not a second


async def test_the_real_reply_to_si_may_arrive_after_a_last_stream_line() -> None:
    """SI ends an SIR stream [F12], but "one more stream line may precede the reply to the
    cancelling command" [F16 (5)].  The driver cannot tell that line from the reply (both start
    with S), so the real reply arrives when I4 is already out."""
    line = wxs205(
        {
            b"SI": [[(0.0, S_D_129_07_G), (0.01, S_S_100_00_G)], now(S_S_100_00_G)],
            b"I4": [[(0.03, I4_B207696838)]],
        }
    )
    device = on(line)
    await device.connect()
    assert line.sent == CONNECT
    assert device.identity["serial"] == "B207696838"
    assert await device.read("weight_g") == 100.0
    await device.disconnect()


async def test_a_power_on_line_in_the_middle_of_connecting_is_skipped() -> None:
    """The unsolicited 'I4 A' after power-on [F15 g] need not arrive during the first exchange."""
    line = wxs205({b"I2": [[(0.0, I4_B207696838), (0.01, I2_WXS205)]]})
    device = on(line)
    await device.connect()
    assert device.identity["model"] == "WXS205SDU WXA-Bridge"
    await device.disconnect()


async def test_a_stream_that_does_not_stop_fails_the_connection() -> None:
    """Six foreign lines are not a stream winding down ("skipping at most about 5" [F15])."""
    line = wxs205({b"I4": [[(0.0, S_D_129_07_G * 6), (0.01, I4_B207696838)]]})
    with pytest.raises(CommunicationError, match="belongs to another command"):
        await on(line).connect()


async def test_foreign_lines_are_skipped_only_while_connecting() -> None:
    line = wxs205()
    device = on(line)
    await device.connect()
    line.script[b"TA"] = [[(0.0, I4_B207696838), (0.01, TA_A_100_00_G)], now(TA_A_100_00_G)]
    with pytest.raises(CommunicationError, match="belongs to another command"):
        await device.read("tare_weight_g")
    assert await device.read("tare_weight_g") == 100.0  # the late TA reply was waited for and dropped
    assert line.sent[len(CONNECT) :] == [TA, TA]
    await device.disconnect()


async def test_a_failed_reconnect_forgets_what_the_last_connection_learned() -> None:
    emu = emulator()
    device = balance(emu)
    await device.connect()
    assert await device.read("capacity_g") == 220.0
    await device.disconnect()
    emu.fail_next("SI", None)  # switched off - or another balance is being plugged in
    with pytest.raises(CommandTimeoutError, match="did not answer 'SI' within 0.1 s"):
        await device.connect()
    with pytest.raises(NotSupportedError, match="not known"):
        await device.read("capacity_g")  # not the 220 g of a balance that may be gone
    count = len(emu.received)
    with pytest.raises(CommunicationError, match="was not sent"):
        await device.read("weight_g")
    assert len(emu.received) == count


# -- late, split and duplicated replies, against literal bytes ----------------------------


async def test_a_late_stable_weight_is_dropped_and_the_next_reading_is_the_new_one() -> None:
    line = wxs205(
        {
            b"S": [[(0.15, b"S S      50.00 g\r\n")]],
            b"SI": [now(S_S_100_00_G), now(S_D_129_07_G)],  # the first one is used up by connect
        }
    )
    device = on(line, settle_timeout_s=2.0)
    await device.connect()
    with pytest.raises(CommandTimeoutError, match="within 0.05 s"):
        await device.invoke("read_weight", {"timeout_s": 0.05})
    reading = await device.invoke("read_weight", {"stable_only": False})
    assert reading == {"weight_g": 129.07, "is_stable": False}  # not the 50.00 g that came late
    assert line.sent[len(CONNECT) :] == [S, SI]
    await device.disconnect()


async def test_an_abandoned_stable_read_holds_the_line_for_the_settle_limit_not_for_its_own_timeout() -> None:
    """The balance answers S within its own stability limit, however patient the caller was."""
    line = wxs205({b"S": [NEVER]})
    device = on(line, settle_timeout_s=1.0)
    await device.connect()
    started = time.monotonic()
    task = asyncio.ensure_future(device.invoke("read_weight", {"timeout_s": 30}))
    await until_sent(line.sent, S)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await device.read("weight_g") == 100.0
    # Held for the settle limit after 'S' went out (less at most a timer tick) - not less, and not
    # for the read's own 30 s.
    assert 0.9 <= time.monotonic() - started < device.options.settle_timeout_s + 2.0
    await device.disconnect()


async def test_a_dynamic_weight_line_is_not_the_reply_to_a_stable_read() -> None:
    """'S' is answered 'S S', 'S I', 'S +' or 'S -' [F12].  An 'S D' line after it is a stream line
    [F16 (5)] or the print key: the read fails, and the reply proper is awaited before the next command."""
    line = wxs205(
        {
            b"S": [[(0.0, S_D_129_07_G), (0.04, S_S_100_00_G)]],
            b"SI": [now(S_S_100_00_G), [(0.05, b"S S      42.00 g\r\n")]],
        }
    )
    # SI's answer is late on purpose (after the 100.00 g still on its way), so its limit is far
    # above that delay: a timer that fires tens of milliseconds late must not decide this test.
    device = on(line, immediate_timeout_s=1.0)
    await device.connect()
    with pytest.raises(CommunicationError, match="got 'S D     129.07 g', which belongs to another command"):
        await device.invoke("read_weight", {"timeout_s": 1})
    # Sent at once, SI would have been answered by the 100.00 g that was still on its way.
    assert await device.read("weight_g") == 42.0
    assert line.sent[len(CONNECT) :] == [S, SI]
    await device.disconnect()


async def test_a_stream_started_by_other_software_and_then_a_stable_read() -> None:
    """ "One more stream line may precede the reply to the cancelling command" [F16 (5)].  On a load
    that has not settled that line is 'S D': the read fails, and the next one finds a quiet line."""
    emu = emulator()
    device = balance(emu, settle_timeout_s=2.0)
    await device.connect()
    emu.place(30.0, settle_s=0.15)
    assert emu.receive(b"SIR\r\n") == b"S D      30.00 g\r\n"  # other software starts a stream
    with pytest.raises(CommunicationError, match="got 'S D      30.00 g', which belongs to another"):
        await device.invoke("read_weight", {"timeout_s": 1})
    # The 'S' ended the stream.  Its own reply came when the load had settled, and was dropped.
    assert await device.invoke("read_weight", {"timeout_s": 1}) == {"weight_g": 30.0, "is_stable": True}
    assert emu.received[-2:] == [S, S]
    await device.disconnect()


async def test_should_a_balance_answer_a_stable_read_with_a_dynamic_value_it_is_still_not_a_reading() -> None:
    """No source has 'S' answered with 'S D'.  If a balance does it: an error, a bounded wait for the
    reply proper that never comes, and the line works again - never a dynamic value passed as stable."""
    emu = emulator()
    device = balance(emu, settle_timeout_s=1.0)
    await device.connect()
    emu.fail_next("S", S_D_129_07_G)
    started = time.monotonic()
    with pytest.raises(CommunicationError, match="belongs to another command"):
        await device.invoke("read_weight", {})
    emu.place(3.0, settle_s=0.0)
    assert await device.read("weight_g") == 3.0
    # The line was held for the settle limit after 'S' went out (less at most a timer tick), and
    # then for no longer.
    assert 0.9 <= time.monotonic() - started < device.options.settle_timeout_s + 2.0
    await device.disconnect()


async def test_a_reply_arriving_in_pieces_is_one_reply() -> None:
    pieces = [(0.0, S_D_129_07_G[:3]), (0.01, S_D_129_07_G[3:11]), (0.02, S_D_129_07_G[11:])]
    line = wxs205({b"SI": [now(S_S_100_00_G), pieces]})
    device = on(line)
    await device.connect()
    assert await device.read("weight_g") == 129.07
    await device.disconnect()


async def test_the_rest_of_a_reply_that_came_too_late_is_not_read_as_a_reply() -> None:
    line = wxs205(
        {
            b"SI": [
                now(S_S_100_00_G),
                [(0.0, b"S S     10"), (0.12, b"0.00 g\r\n")],
                now(b"S S       7.00 g\r\n"),
            ]
        }
    )
    device = on(line)
    await device.connect()
    with pytest.raises(CommandTimeoutError, match="did not answer 'SI' within 0.1 s"):
        await device.read("weight_g")
    assert await device.read("weight_g") == 7.0  # neither the late 100.00 g nor an error from its tail
    await device.disconnect()


async def test_a_duplicated_reply_is_dropped_not_taken_for_the_next_answer() -> None:
    line = wxs205({b"T": [now(T_S_100_00_G, T_S_100_00_G)]})
    device = on(line)
    await device.connect()
    await device.invoke("tare")
    assert await device.read("tare_weight_g") == 100.0  # the second 'T S' was discarded before TA went out
    assert await device.read("weight_g") == 100.0
    await device.disconnect()


async def test_an_extra_line_with_the_id_of_the_request_cannot_be_told_from_its_reply() -> None:
    """A limit of the protocol, pinned here so that nobody takes it for covered: MT-SICS lines have no
    sequence number.  A line the balance sends by itself during a weight read - the print key, a stream
    [F15]; that it looks like an 'S S' line is an assumption - is taken for the reading.  It is a weight
    the balance sent at that moment; the reply proper is dropped before the next command goes out."""
    line = wxs205({b"S": [[(0.0, b"S S      55.00 g\r\n"), (0.02, S_S_100_00_G)]]})
    device = on(line)
    await device.connect()
    assert await device.invoke("read_weight", {}) == {"weight_g": 55.0, "is_stable": True}
    await asyncio.sleep(0.04)  # the reply proper arrives; nobody is reading
    assert await device.read("tare_weight_g") == 100.0  # not failed by a stale 'S S' line
    assert line.sent[len(CONNECT) :] == [S, TA]
    await device.disconnect()


async def test_handshake_bytes_around_and_inside_a_line() -> None:
    """Where a balance using XON/XOFF puts those bytes is not documented [F10]; they carry no data."""
    line = wxs205(
        {
            b"SI": [
                now(S_S_100_00_G),
                now(b"\x13" + S_D_129_07_G + b"\x11"),
                now(b"\x11S S \x13    100.00 g\r\n"),
            ]
        }
    )
    device = on(line)
    await device.connect()
    assert await device.read("weight_g") == 129.07
    assert await device.read("weight_g") == 100.0
    await device.disconnect()


# -- tare and zero whose outcome nobody knows ------------------------------------------------


@pytest.mark.parametrize(
    ("command", "wire", "done", "shown_by"),
    [("tare", b"T", "tared", "tare_weight_g"), ("zero", b"Z", "set a new zero", "weight_g")],
)
async def test_a_tare_or_zero_without_a_reply_is_unknown_not_failed(
    command: str, wire: bytes, done: str, shown_by: str
) -> None:
    """The balance waits for stability before it acts, and may still act after labmux gave up."""
    line = wxs205({wire: [NEVER]})
    device = on(line, settle_timeout_s=0.15)
    await device.connect()
    with pytest.raises(CommandTimeoutError) as info:
        await device.invoke(command)
    assert info.value.message == (
        f"the balance did not answer {wire.decode()!r} within 0.15 s; "
        f"it is not known whether the balance {done}"
    )
    assert shown_by in (info.value.hint or "")
    await device.disconnect()


async def test_an_immediate_command_without_a_reply_names_the_command_and_its_limit() -> None:
    line = wxs205({b"TA": [NEVER]})
    device = on(line, settle_timeout_s=0.5)
    await device.connect()
    with pytest.raises(CommandTimeoutError) as info:
        await device.read("tare_weight_g")
    assert info.value.message == "the balance did not answer 'TA' within 0.1 s"
    assert "9600" in (info.value.hint or "")
    await device.disconnect()


async def test_an_unsolicited_line_during_tare_leaves_the_outcome_unknown() -> None:
    """A print-key line [F15] fails the exchange - and the balance goes on and tares."""
    line = wxs205(
        {
            b"T": [[(0.0, b"S S      55.00 g\r\n"), (0.05, b"T S      55.00 g\r\n")]],
            b"TA": [now(b"TA A      55.00 g\r\n")],
        }
    )
    device = on(line)
    await device.connect()
    with pytest.raises(
        CommunicationError, match="another command; it is not known whether the balance tared"
    ) as info:
        await device.invoke("tare")
    assert "tare_weight_g" in (info.value.hint or "")
    assert await device.read("tare_weight_g") == 55.0  # asked only after the late 'T S' had come
    assert line.sent[len(CONNECT) :] == [T, TA]
    await device.disconnect()


async def test_cancelling_a_tare_sends_nothing_more_and_leaves_the_line_usable() -> None:
    # The tare's reply comes a second after it went out: the tare is cancelled while it waits.
    line = wxs205({b"T": [[(1.0, b"T S      55.00 g\r\n")]], b"TA": [now(b"TA A      55.00 g\r\n")]})
    device = on(line, settle_timeout_s=2.0)
    await device.connect()
    task = asyncio.ensure_future(device.invoke("tare"))
    await until_sent(line.sent, T)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await device.stop()  # what the core does after a cancellation
    await device.stop()
    assert line.sent[len(CONNECT) :] == [T]  # no '@', no 'C': the balance is left to finish
    assert await device.read("tare_weight_g") == 55.0
    assert line.sent[len(CONNECT) :] == [T, TA]
    await device.disconnect()


async def test_a_line_that_fails_before_the_tare_went_out_says_that_it_was_not_sent() -> None:
    """The port fails while the late reply to an abandoned 'S' is awaited: 'T' never reached the wire,
    and the error must not leave the reader wondering whether the balance tared."""
    line = wxs205({b"S": [NEVER]})
    device = on(line)
    await device.connect()
    with pytest.raises(CommandTimeoutError):
        await device.invoke("read_weight", {"timeout_s": 0.02})
    line.broken = OSError(5, "Input/output error")  # the USB adapter is pulled out
    with pytest.raises(CommunicationError) as info:
        await device.invoke("tare")
    assert info.value.message == "'T' was not sent: read: OSError: [Errno 5] Input/output error"
    assert "reconnect" in (info.value.hint or "")
    assert line.sent[len(CONNECT) :] == [S]
    await device.disconnect()


@pytest.mark.parametrize("carried_out", [True, False])
async def test_a_damaged_tare_reply_proves_nothing_either_way(carried_out: bool) -> None:
    emu = emulator()
    device = balance(emu)
    await device.connect()
    emu.place(30.0)
    emu.fail_next("T", b"T S      3O.00 g\r\n", executed=carried_out)  # a letter O where a zero was
    with pytest.raises(CommunicationError, match="does not have the form") as info:
        await device.invoke("tare")
    assert "does not prove that the balance tared" in (info.value.hint or "")
    assert await device.read("tare_weight_g") == (30.0 if carried_out else 0.0)
    await device.disconnect()


async def test_through_a_lab_a_lost_tare_reply_is_recorded_as_unknown(ctx: CallContext) -> None:
    emu = emulator()
    lab = make_lab()
    lab.add_device(balance(emu, settle_timeout_s=0.1))
    async with lab:
        emu.place(30.0)
        emu.fail_next("T", None, executed=True)  # the balance tares; its reply is lost [F16 (9)]
        job = await lab.execute("balance_1", "tare", ctx=ctx)
        assert job.state is JobState.FAILED
        assert job.error is not None and job.error["code"] == "timeout"
        assert "it is not known whether the balance tared" in job.error["message"]
        readings = await lab.read("balance_1", ["tare_weight_g"])
        assert readings["tare_weight_g"] == {"value": 30.0, "unit": "g"}
        assert AT not in emu.received


# -- more switches of the emulator for what the sources leave open ------------------------------


@pytest.mark.parametrize("ignores", [False, True])
async def test_a_command_that_reaches_a_balance_still_waiting_either_reading(ignores: bool) -> None:
    """What a balance does with a command sent while S / Z / T waits is not settled: it answers
    '<ID> I' [F13, F16 (9)] or "ignores entire commands" [F10].  Either way the caller gets an
    error that says to retry - never a value."""
    emu = emulator(ignores_while_busy=ignores)
    device = balance(emu, settle_timeout_s=0.1)  # less patience than the balance's own 30 s
    await device.connect()
    emu.place(55.0, settle_s=1e9)
    with pytest.raises(CommandTimeoutError, match="it is not known whether the balance tared"):
        await device.invoke("tare")
    with pytest.raises((DeviceBusyError, CommandTimeoutError)) as info:
        await device.read("weight_g")
    assert type(info.value) is (CommandTimeoutError if ignores else DeviceBusyError)
    assert info.value.retryable
    assert emu.received[-2:] == [T, SI]
    await device.disconnect()


@pytest.mark.parametrize(
    ("status", "error", "text"),
    [
        ("-", DeviceError, "taring range"),
        ("L", DeviceError, "logical error"),
        ("I", DeviceBusyError, "at present"),
        ("EL", DeviceError, "EL"),
    ],
)
async def test_tare_below_zero_whatever_the_balance_calls_it(
    status: str, error: type[Exception], text: str
) -> None:
    """'T -' is recollection only [F15 d]; every candidate reply fails the tare and nothing is stored."""
    emu = emulator(negative_tare_status=status)
    device = balance(emu)
    await device.connect()
    emu.place(-1.0)
    with pytest.raises(error, match=text):
        await device.invoke("tare")
    assert await device.read("tare_weight_g") == 0.0
    await device.disconnect()


async def test_delta_range_balance_outside_its_fine_range() -> None:
    """ "On DeltaRange balances the last decimal is a space outside the fine range" [F11]."""
    emu = emulator(delta_range_above_g=50.0)
    device = balance(emu)
    await device.connect()
    emu.place(20.0)
    assert emu.receive(SI) == b"S S      20.00 g\r\n"
    emu.place(100.0)
    assert emu.receive(SI) == b"S S     100.0  g\r\n"
    assert await device.invoke("read_weight", {}) == {"weight_g": 100.0, "is_stable": True}
    emu.place(100.06)  # shown with one decimal place fewer
    assert await device.read("weight_g") == 100.1
    await device.disconnect()


async def test_emulated_reset_cancels_a_tare_that_is_still_waiting() -> None:
    """'@' "cancels commands running on that interface" [F12]: a T that was waiting must not tare later."""
    emu = emulator()
    # Half a second to settle: long against how late a busy computer runs the next line.
    emu.place(30.0, settle_s=0.5)
    assert emu.receive(T) == b""  # waiting for the load to settle
    assert emu.receive(AT) == b'I4 A "0123456789"\r\n'
    await asyncio.sleep(0.55)
    assert emu.receive(TA) == b"TA A       0.00 g\r\n"
    # Without '@' the balance tares when the load has settled - and not before.
    emu.place(30.0, settle_s=0.5)
    assert emu.receive(T) == b""
    assert emu.tare_g == 0.0
    await asyncio.sleep(0.55)
    assert emu.receive(TA) == b"T S      30.00 g\r\nTA A      30.00 g\r\n"


# -- nothing a caller passes reaches the wire -------------------------------------------------------


async def test_nothing_a_caller_passes_reaches_the_wire(bal: MtSicsBalance, emu: MtSicsEmulator) -> None:
    count = len(emu.received)
    refused: list[tuple[str, dict[str, Any]]] = [
        ("read_weight", {"timeout_s": "5\r\n@"}),
        ("read_weight", {"stable_only": "SIR"}),
        ("read_weight", {"unit": "kg"}),
        ("read_weight", {"timeout_s": 0}),
        ("read_weight", {"timeout_s": float("inf")}),
        ("read_weight", {"timeout_s": 601}),
        ("tare", {"value": "12.5 g"}),
        ("zero", {"immediately": True}),
    ]
    for command, params in refused:
        with pytest.raises(InvalidParametersError):
            await bal.invoke(command, params)
    for command in ["@", "TA 12.5 g", "TAC", "M01"]:
        with pytest.raises(UnknownCommandError):
            await bal.invoke(command, {})
    for name in ["@", "TAC", "weight_g\r\n@"]:
        with pytest.raises(UnknownPropertyError):
            await bal.read(name)
    assert sent_after(emu, count) == []
    await bal.invoke("read_weight", {"timeout_s": 0.5})
    await bal.invoke("read_weight", {"stable_only": False, "timeout_s": 600})
    await bal.invoke("tare")
    await bal.invoke("zero")
    await bal.read_all()
    # Every line ever written is one of the driver's nine constants.
    assert set(emu.received) <= {SI, S, Z, T, TA, I2, b"I0\r\n", b"I3\r\n", b"I4\r\n"}


async def test_the_emulated_transport_lets_a_late_reply_arrive_before_it_resynchronises() -> None:
    """Without the driver's catch-up: a reply due within resync_settle_s of an abandoned exchange is
    waited for and discarded by the transport, so the next request gets its own reply."""
    emu = emulator()
    transport = MtSicsEmulatedTransport(emu, resync_settle_s=0.1, resync_timeout_s=1.0)
    await transport.open()
    try:
        emu.place(10.0, settle_s=0.05)
        with pytest.raises(CommandTimeoutError):
            await transport.query(b"S\r\n", terminator=b"\r\n", timeout_s=0.01)
        reply = await transport.query(b"I4\r\n", terminator=b"\r\n", timeout_s=0.5)
        assert reply.startswith(b'I4 A "'), reply
        assert emu.seconds_to_next_reply() is None
    finally:
        await transport.close()


def test_d11_every_finding_the_driver_cites_is_a_protocol_note_on_its_page() -> None:
    """A maintainer can look up why the driver does what it does: [F15 (a)] leads to a note."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    source = (root / "src" / "labmux" / "drivers" / "mettler.py").read_text(encoding="utf-8")
    page = (root / "docs" / "drivers" / "mettler-sics.md").read_text(encoding="utf-8")
    cited = set(re.findall(r"\bF[0-9]{2}\b", source))
    noted = set(re.findall(r"^### (F[0-9]{2})$", page, flags=re.MULTILINE))
    assert cited and cited <= noted, sorted(cited - noted)
    assert "docs/drivers/mettler-sics.md" in source and "## Protocol notes" in page


def test_g3_what_connecting_does_is_published_before_anyone_connects() -> None:
    """Connecting sends SI, which ends a stream other software may rely on: describe_device says so."""
    effects = MtSicsBalance.connect_effects
    assert "SI" in effects and "stream" in effects
    assert balance(emulator()).descriptor().to_dict()["connect_effects"] == effects
