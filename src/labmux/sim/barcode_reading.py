"""Simulated barcode reader.

The reader scans in attempts: each takes a random time around
``barcode_decode_s`` (focus, exposure, decoding) and decodes whatever code is
in front of the window at its end.  The item in front of the reader is
``sim_barcode_in_view``, which tests and composed instruments set; the reader
only reports it, so a result is always a code that was there during the call.

The attempts of a scan are counted in simulated time from its start, not read
off the clock as they happen: how many attempts fit into ``timeout_s`` - and
with it how many numbers the scan draws from the device's seeded generator,
which every other reading of the device shares - then depends on the seed and
the timeout alone, not on how punctually the timers of the machine fire.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from labmux.capabilities.barcode_reading import BarcodeReading, BarcodeResult
from labmux.errors import CommandTimeoutError

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimBarcodeReading"]


class SimBarcodeReading(BarcodeReading):
    """Simulated fixed-mount 1D/2D barcode reader.

    A scan attempt takes between half and one and a half times
    ``barcode_decode_s``; ``read_barcode`` returns the code in front of the
    window at the end of the first attempt that finds one, and fails with a
    timeout when none has by ``timeout_s``, as a scanner in trigger mode does.
    It starts with a plate label of the form ``PLT`` and six digits in view,
    drawn from the seeded generator; set ``sim_barcode_in_view`` to None (or
    an empty string) for an empty window or an unreadable label.  The reader
    has no moving parts and nothing to stop.

    Simulation state:
        sim_barcode_in_view: content of the code in front of the reader, or None.
        sim_barcode_symbology: its symbology, lower case ('code128', 'datamatrix', ...).
        sim_barcode_last: content of the latest successful read, or None.

    Options:
        barcode_decode_s (0.2): typical duration of one scan attempt.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random

    def sim_init(self) -> None:
        self.sim_barcode_in_view: str | None = f"PLT{self.rng.randrange(1_000_000):06d}"
        self.sim_barcode_symbology = "code128"
        self.sim_barcode_last: str | None = None

    async def _sim_barcode_wait(self, due: float) -> None:
        # Until a point on the simulated clock: a late timer shortens the next wait.
        while (left := due - self.clock.now()) > 0:
            await self.clock.sleep(left)

    async def read_barcode(self, timeout_s: float = 3.0) -> BarcodeResult:
        """Scan until a code is decoded or ``timeout_s`` has passed."""
        attempt_s = max(0.001, float(getattr(self.options, "barcode_decode_s", 0.2)))
        started = self.clock.now()
        scanned = 0.0  # simulated seconds of scanning so far, by the attempts' own durations
        while True:
            step = attempt_s * (0.5 + self.rng.random())
            if scanned + step > timeout_s:
                await self._sim_barcode_wait(started + timeout_s)
                raise CommandTimeoutError(
                    f"no barcode was read within {timeout_s:g} s",
                    hint="Check that the item is in front of the reader with its label towards the "
                    "window, then read again; a damaged label may need a person to read it.",
                )
            scanned += step
            await self._sim_barcode_wait(started + scanned)
            code = self.sim_barcode_in_view
            if code:  # an empty string is no code: never returned
                self.sim_barcode_last = code
                return {"barcode": code, "symbology": self.sim_barcode_symbology}

    async def last_barcode(self) -> str | None:
        """Content of the latest successful read."""
        return self.sim_barcode_last
