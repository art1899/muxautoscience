"""The driver against its emulator: the conformance kit, the interlock, a stop from elsewhere, identity."""

from __future__ import annotations

import asyncio

import pytest
from labmux import CallContext, Lab, SafetyPolicy
from labmux.config import build_lab
from labmux.errors import CommandStoppedError, IdentityMismatchError, InterlockError
from labmux.model import Maturity
from labmux.sim import build_twin
from labmux.testing import check_driver
from labmux.transports import EmulatedTransport

from acme_labmux.driver import AcmeUvChamber, AcmeUvEmulator

pytestmark = pytest.mark.anyio

EXPOSURE = {"intensity_pct": 50, "duration_s": 0.05}


def chamber(emulator: AcmeUvEmulator) -> AcmeUvChamber:
    transport = EmulatedTransport(emulator, write_termination="\r\n", read_termination="\r\n")
    return AcmeUvChamber("uv_1", transport=transport, simulated=True)


async def test_conforms() -> None:
    report = await check_driver(AcmeUvChamber, exercise={"expose_uv": EXPOSURE})
    assert report.ok, report.summary()
    assert report.warnings == []
    assert report.not_exercised == []


async def test_the_generic_twin_built_from_the_simulator_conforms() -> None:
    # What simulate: true would build for a driver of this capability without an emulator.
    twin, missing = build_twin(AcmeUvChamber)
    assert missing == ["device-specific 'lamp_hours_h'"]
    report = await check_driver(twin, exercise={"expose_uv": EXPOSURE})
    assert report.ok, report.summary()


async def test_an_exposure_returns_what_it_did() -> None:
    emulator = AcmeUvEmulator()
    device = chamber(emulator)
    await device.connect()
    result = await device.invoke("expose_uv", {"intensity_pct": 42.4, "duration_s": 0.02})
    assert result == {"exposed_s": 0.02, "intensity_pct": 42.0, "lamp_hours_h": 1234.5}
    assert emulator.received[1:3] == ["PWR 42", "ON"]  # after the *IDN? of connect
    assert emulator.received[-2:] == ["OFF", "HOURS?"]  # switched off at the end, then the result
    assert emulator.lamp_on is False
    await device.disconnect()


async def test_the_lamp_is_not_switched_on_while_the_door_is_open() -> None:
    emulator = AcmeUvEmulator()
    lab = Lab("test", policy=SafetyPolicy(confirm_at=None, supervise_experimental=False))
    lab.add_device(chamber(emulator))
    async with lab:
        emulator.open_door()
        with pytest.raises(InterlockError, match="door is open"):
            await lab.execute("uv_1", "expose_uv", EXPOSURE, ctx=CallContext(actor="script:test"))
    assert "ON" not in emulator.received


async def test_a_stop_from_elsewhere_never_reports_success() -> None:
    emulator = AcmeUvEmulator()
    device = chamber(emulator)
    await device.connect()
    exposure = asyncio.ensure_future(device.invoke("expose_uv", {"intensity_pct": 50, "duration_s": 3}))
    await asyncio.sleep(0.05)
    emulator.open_door()  # a person opens the door: the instrument switches the lamp off itself
    with pytest.raises(CommandStoppedError, match="stopped before its 3 s were up"):
        await exposure
    await device.disconnect()


async def test_another_instrument_is_refused() -> None:
    class Impostor(AcmeUvEmulator):
        def handle(self, line: str) -> str:
            return "OTHER,BOX,1,1" if line == "*IDN?" else super().handle(line)

    device = chamber(Impostor())
    with pytest.raises(IdentityMismatchError, match="not an ACME UVC-1"):
        await device.connect()


async def test_simulate_true_runs_the_driver_against_its_emulator() -> None:
    lab = build_lab({"devices": {"uv_1": {"driver": "acme.uv_chamber", "simulate": True}}})
    device = lab.device("uv_1")
    assert isinstance(device, AcmeUvChamber)
    assert device.simulated
    assert type(device).maturity is Maturity.EXPERIMENTAL
