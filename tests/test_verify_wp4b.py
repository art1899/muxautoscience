"""Verification of work package 4b: defects found on sibling paths of its fixes.

Each test failed on the tree as work package 4b left it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from labmux import CallContext, Device, Lab, Maturity, Risk, SafetyPolicy, command
from labmux.errors import ConfigurationError
from labmux.tools import Toolset
from labmux.transports.emulated import EmulatedTransport, ScriptedEmulator

pytestmark = pytest.mark.anyio

# --------------------------------------------------------------------------
# DRV-8: Device.state only takes a DeviceState - also when a driver class
# defines a 'state' of its own, which used to hide the property


def _pump_with(namespace: dict[str, Any]) -> type[Device]:
    async def stop(self: Device) -> None:
        return None

    @command(risk=Risk.LOW)
    async def dose(self: Device) -> None:
        """Dose."""

    return type("Pump", (Device,), {"maturity": Maturity.VERIFIED, "stop": stop, "dose": dose, **namespace})


@pytest.mark.parametrize(
    ("namespace", "names"),
    [
        ({"state": "idle"}, "state"),
        ({"state": property(lambda self: "idle")}, "state"),
        ({"commands": {"dose": b"DS"}}, "commands"),
        ({"properties": {}, "capabilities": []}, "capabilities, properties"),
    ],
)
def test_a_driver_class_cannot_define_what_the_lab_reads_about_the_device(
    namespace: dict[str, Any], names: str
) -> None:
    with pytest.raises(
        ConfigurationError, match=f"Pump: {names} (is a name|are names) that labmux.Device uses"
    ):
        _pump_with(namespace)


async def test_a_driver_with_its_own_state_attribute_never_runs_a_command_unconnected() -> None:
    """The reviewer's case, written with a class attribute: refused where the class is written."""

    def setup(self: Device) -> None:
        self.state = "idle"  # type: ignore[assignment]

    with pytest.raises(ConfigurationError):
        _pump_with({"state": "idle", "setup": setup})
    # Without the class attribute the setter refuses it, as decision 14 says.
    with pytest.raises(TypeError, match="only takes a labmux.DeviceState"):
        _pump_with({"setup": setup})("p")
    # A driver that keeps its own state elsewhere is untouched.
    pump = _pump_with({"pump_state": "idle"})("p")
    lab = Lab("t", policy=SafetyPolicy(confirm_at=None))
    lab.add_device(pump)
    result = await Toolset(lab).call(
        "execute_command", {"device_id": "p", "command": "dose"}, CallContext(actor="model:x", source="mcp")
    )
    assert result.is_error and result.data["error"]["code"] == "device_not_connected"


# --------------------------------------------------------------------------
# N16: a connection that is given up releases the transport even when the
# undo (on_disconnect) is itself interrupted


class _SlowBridge(Device):
    """A bridge whose instrument does not answer and whose session does not close."""

    maturity = Maturity.VERIFIED
    transport_kind = "stream"

    async def stop(self) -> None:
        return None

    async def on_connect(self) -> None:
        self.opened = True

    async def identify(self) -> dict[str, Any]:
        await asyncio.sleep(60)
        return {}

    async def on_disconnect(self) -> None:
        await asyncio.sleep(60)


async def test_a_connection_given_up_twice_still_releases_the_transport() -> None:
    transport = EmulatedTransport(ScriptedEmulator({}))
    bridge = _SlowBridge("b_1", transport=transport, simulated=False)
    task = asyncio.ensure_future(bridge.connect())
    await asyncio.sleep(0.02)
    task.cancel()  # the lab's connect time-out: on_disconnect() starts undoing
    await asyncio.sleep(0.02)
    task.cancel()  # and the lab is closed meanwhile: the undo is interrupted
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bridge._holds_transport is False
    assert not transport.is_open
