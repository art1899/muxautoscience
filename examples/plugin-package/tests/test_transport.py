"""The pipe transport: the real driver over a real OS pipe to the emulator in a child process."""

from __future__ import annotations

import sys

import pytest
from labmux.errors import CommunicationError, ConfigurationError

from acme_labmux.driver import AcmeUvChamber
from acme_labmux.transport import PipeTransport

pytestmark = pytest.mark.anyio

EMULATOR = [sys.executable, "-m", "acme_labmux.driver"]


def pipe(command: list[str]) -> PipeTransport:
    return PipeTransport.from_config(
        {"command": command, "write_termination": "\r\n", "read_termination": "\r\n"}
    )


async def test_the_driver_works_over_a_pipe() -> None:
    device = AcmeUvChamber("uv_1", transport=pipe(EMULATOR))
    await device.connect()
    try:
        assert device.identity["model"] == "UVC-1"
        assert await device.read("door_closed") is True
        result = await device.invoke("expose_uv", {"intensity_pct": 30, "duration_s": 0.05})
        assert result["intensity_pct"] == 30.0
        assert await device.read("uv_lamp_on") is False
    finally:
        await device.disconnect()
    assert not device.transport.is_open


async def test_a_missing_program_is_a_communication_error() -> None:
    device = AcmeUvChamber("uv_1", transport=pipe(["/nonexistent/uvc1-relay"]))
    with pytest.raises(CommunicationError, match="cannot start"):
        await device.connect()


async def test_a_program_that_ends_is_noticed() -> None:
    device = AcmeUvChamber("uv_1", transport=pipe([sys.executable, "-c", "pass"]))
    with pytest.raises(CommunicationError):
        await device.connect()


def test_unknown_settings_are_refused() -> None:
    with pytest.raises(ConfigurationError):
        PipeTransport.from_config({"command": EMULATOR, "baudrate": 9600})
    with pytest.raises(ConfigurationError, match="non-empty list"):
        PipeTransport.from_config({"command": "python -m acme_labmux.driver"})
