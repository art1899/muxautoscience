"""Driver ``acme.uv_chamber`` for the ACME UVC-1 UV chamber, and an emulator of its protocol.

The ACME UVC-1 does not exist.  It stands in for the kind of instrument a
driver author meets every day - a box with a lamp, a door switch and a
line-based serial protocol - so that this example can show the whole shape of
a driver without pretending to support real hardware.  Its manual, in full:

==============  ===============================  =========================
sent            meaning                          reply
==============  ===============================  =========================
``*IDN?``       who are you                      ``ACME,UVC-1,<serial>,<firmware>``
``DOOR?``       door state                       ``1`` closed, ``0`` open
``LAMP?``       lamp state                       ``1`` on, ``0`` off
``HOURS?``      lamp operating hours             e.g. ``1234.5``
``PWR <n>``     lamp power, whole percent 10-100 ``OK`` or ``ERR 3``
``ON``          lamp on                          ``OK`` or ``ERR 2``
``OFF``         lamp off                         ``OK``
==============  ===============================  =========================

Every line ends in CR LF, at 9600 baud, 8N1.  ``ERR 1`` is an unknown
command, ``ERR 2`` "door open", ``ERR 3`` "value out of range".  Opening the
door switches the lamp off in the instrument itself.

The emulator, :class:`AcmeUvEmulator`, plays the instrument's side of that
protocol.  The driver returns it from :meth:`AcmeUvChamber.simulator`, so
``simulate: true`` and the conformance checks run *this driver's own code*,
parsing included, with nothing plugged in.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from typing import Annotated, Any, ClassVar

from labmux import Device, Maturity, Q, prop, run_for
from labmux.errors import (
    CommandStoppedError,
    CommunicationError,
    DeviceError,
    IdentityMismatchError,
    InterlockError,
)
from labmux.transports import BaseTransport, EmulatedTransport, LineEmulator, StreamTransport
from pydantic import BaseModel

from acme_labmux.capability import AcmeUvExposure, UvExposureResult

__all__ = ["AcmeUvChamber", "AcmeUvEmulator", "ChamberExposureResult", "main"]

_ERRORS = {
    "1": "the chamber did not understand the command",
    "2": "the chamber door is open",
    "3": "the value is out of the chamber's range",
}


class ChamberExposureResult(UvExposureResult):
    """The capability's result, plus a field that only this instrument reports.

    A driver may add fields to a capability's result type; the declared ones
    are checked, the added ones are passed on.  Declaring them in a subclass
    of the result type keeps the driver's code typed.
    """

    lamp_hours_h: Annotated[float, Q(description="Lamp operating hours after the exposure.")]


class AcmeUvChamber(Device, AcmeUvExposure):
    """ACME UVC-1 UV chamber (a made-up instrument): timed UV-C exposure behind a door switch.

    The lamp runs at 10 to 100 % power in whole percent; exposures last at
    most one hour.  A stop switches the lamp off and leaves the door as it is.
    """

    driver = "acme.uv_chamber"
    vendor = "ACME"
    model = "UVC-1"
    # Written from a manual and run against an emulator only.  Only a person at
    # the bench can make it anything else.
    maturity = Maturity.EXPERIMENTAL
    transport_kind = "stream"
    transport_defaults: ClassVar[Mapping[str, Any]] = {
        "baudrate": 9600,
        "write_termination": "\r\n",
        "read_termination": "\r\n",
    }
    # The capability allows 1-100 % and up to two hours; this lamp does less.
    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {
        "expose_uv": {"intensity_pct": {"min": 10, "max": 100}, "duration_s": {"max": 3600}},
    }

    transport: StreamTransport
    _idn: list[str]

    @classmethod
    def simulator(cls, options: BaseModel) -> BaseTransport | None:
        return EmulatedTransport(AcmeUvEmulator(), write_termination="\r\n", read_termination="\r\n")

    # -- talking to the instrument ----------------------------------------------------------

    async def _ok(self, line: str) -> None:
        """Send a command that answers ``OK`` or ``ERR <n>``."""
        reply = await self.transport.ask(line)
        if reply == "OK":
            return
        code = reply[4:].strip() if reply.startswith("ERR ") else None
        if code is not None:
            raise DeviceError(
                f"{self.id}: {_ERRORS.get(code, 'the chamber reported an error')} (sent {line!r})",
                device_code=code,
                hint="Read door_closed and uv_lamp_on to see the chamber's state.",
            )
        raise CommunicationError(
            f"{self.id}: unexpected reply {reply!r} to {line!r}",
            hint="Check that the instrument on this port is an ACME UVC-1 and that the line settings "
            "are 9600 baud, 8N1.",
        )

    async def _flag(self, query: str) -> bool:
        """Ask a question that answers ``1`` or ``0``."""
        reply = await self.transport.ask(query)
        if reply not in ("0", "1"):
            raise CommunicationError(f"{self.id}: unexpected reply {reply!r} to {query!r}")
        return reply == "1"

    # -- lifecycle --------------------------------------------------------------------------

    async def on_connect(self) -> None:
        reply = await self.transport.ask("*IDN?")
        parts = [part.strip() for part in reply.split(",")]
        if len(parts) != 4 or parts[:2] != ["ACME", "UVC-1"]:
            raise IdentityMismatchError(
                f"{self.id}: the instrument answered {reply!r}, which is not an ACME UVC-1",
                hint="Check which instrument is connected to this port.",
            )
        self._idn = parts

    async def identify(self) -> dict[str, Any]:
        _, model, serial, firmware = self._idn
        return {"vendor": "ACME", "model": model, "serial": serial, "firmware": firmware}

    async def stop(self) -> None:
        # Idempotent: OFF answers OK whether or not the lamp was on.  It does not wait for
        # anything and does not depend on what an interrupted command was doing.
        await self._ok("OFF")

    async def precheck(self, command: str, params: Mapping[str, Any]) -> None:
        # Called when the request is submitted and again right before it runs: one cheap query,
        # no side effects.  Never called for stop commands.
        if command == "expose_uv" and not await self._flag("DOOR?"):
            raise InterlockError(
                f"{self.id}: the chamber door is open; the UV lamp cannot be switched on",
                hint="Ask a person to close the chamber door, then send the request again.",
            )

    # -- the capability ---------------------------------------------------------------------

    async def expose_uv(self, intensity_pct: float, duration_s: float) -> ChamberExposureResult:
        power = round(intensity_pct)
        await self._ok(f"PWR {power}")
        try:
            await self._ok("ON")
        except BaseException:
            # The lamp may have come on even though the reply was lost: whatever went wrong,
            # this command switches off what it may have started.
            with contextlib.suppress(Exception):
                await asyncio.shield(self._ok("OFF"))
            raise

        async def sleep(seconds: float) -> None:
            await asyncio.sleep(seconds)
            if not await self._flag("LAMP?"):  # switched off from elsewhere: never report success
                raise CommandStoppedError(
                    f"{self.id}: the UV exposure was stopped before its {duration_s:g} s were up",
                    hint="Read uv_lamp_on and door_closed to see the chamber's state.",
                )

        # run_for switches the lamp off at the end, and also when the wait is cut short.
        await run_for(duration_s, then=self.stop_uv_exposure, sleep=sleep, what="UV exposure")
        return {
            "exposed_s": float(duration_s),
            "intensity_pct": float(power),
            "lamp_hours_h": await self.lamp_hours_h(),
        }

    async def stop_uv_exposure(self) -> None:
        await self._ok("OFF")

    async def uv_lamp_on(self) -> bool:
        return await self._flag("LAMP?")

    async def door_closed(self) -> bool:
        return await self._flag("DOOR?")

    # -- what only this instrument has --------------------------------------------------------

    @prop
    async def lamp_hours_h(self) -> float:
        """Hours the lamp has been on in its life. The manual says to replace it at 8000 h."""
        reply = await self.transport.ask("HOURS?")
        try:
            return float(reply)
        except ValueError:
            raise CommunicationError(f"{self.id}: unexpected reply {reply!r} to 'HOURS?'") from None


class AcmeUvEmulator(LineEmulator):
    """The instrument's side of the UVC-1 protocol, for tests and ``simulate: true``.

    ``door_closed`` and ``lamp_on`` may be changed from a test; :meth:`open_door`
    behaves like a person opening the door (the lamp goes off).
    """

    def __init__(self, serial: str = "UVC1-0042") -> None:
        super().__init__(command_termination="\r\n", reply_termination="\r\n")
        self.serial = serial
        self.door_closed = True
        self.lamp_on = False
        self.power_pct = 100
        self.lamp_hours_h = 1234.5
        #: Every line received, for assertions.
        self.received: list[str] = []

    def reset(self) -> None:
        super().reset()
        self.lamp_on = False  # power-on state

    def open_door(self) -> None:
        self.door_closed = False
        self.lamp_on = False  # the instrument's own interlock

    def handle(self, line: str) -> str:
        self.received.append(line)
        if line == "*IDN?":
            return f"ACME,UVC-1,{self.serial},1.2"
        if line == "DOOR?":
            return "1" if self.door_closed else "0"
        if line == "LAMP?":
            return "1" if self.lamp_on else "0"
        if line == "HOURS?":
            return f"{self.lamp_hours_h:.1f}"
        if line.startswith("PWR "):
            value = line[4:].strip()
            if not value.isdigit() or not 10 <= int(value) <= 100:
                return "ERR 3"
            self.power_pct = int(value)
            return "OK"
        if line == "ON":
            if not self.door_closed:
                return "ERR 2"
            self.lamp_on = True
            return "OK"
        if line == "OFF":
            self.lamp_on = False
            return "OK"
        return "ERR 1"


def main() -> None:
    """Play the instrument on stdin and stdout: ``python -m acme_labmux.driver``.

    For trying the driver over a real pipe (the ``acme.pipe`` transport)
    without the instrument.  Reads lines ending in CR LF, answers each.
    """
    import os
    import sys

    emulator = AcmeUvEmulator()
    emulator.reset()
    stdout = sys.stdout.buffer
    # os.read returns what has arrived, without waiting for a full buffer.
    while chunk := os.read(sys.stdin.fileno(), 4096):
        reply = emulator.receive(chunk)
        if reply:
            stdout.write(reply)
            stdout.flush()


if __name__ == "__main__":
    main()
