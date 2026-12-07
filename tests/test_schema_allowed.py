"""Narrowing an optional parameter with ``allowed`` keeps it optional."""

from __future__ import annotations

from typing import Annotated, Literal

import pytest

from labmux.capability import Capability, Q, command, prop
from labmux.errors import InvalidParametersError
from labmux.model import Risk
from labmux.sim.base import SimDevice

pytestmark = pytest.mark.anyio


class Reader(Capability):
    """A reader that takes plates of several formats."""

    capability_id = "test_reader"

    @command(risk=Risk.SAFE)
    async def read_plate(
        self,
        plate_format: Annotated[
            Literal[96, 384, 1536] | None,
            Q(unit="1", description="Wells of the plate. Omit for the default."),
        ] = None,
        channels: Annotated[
            list[Literal["red", "green", "blue"]] | None, Q(description="Channels to read. Omit for all.")
        ] = None,
    ) -> int:
        """Read the plate and return the number of wells read."""

    @prop
    async def plate_loaded(self) -> bool:
        """Whether a plate is in the reader."""


class SmallReader(Reader, SimDevice):
    """Reads 384- and 1536-well plates in red and green only."""

    driver = "test.small_reader"
    limits = {
        "read_plate": {"plate_format": {"allowed": [384, 1536]}, "channels": {"allowed": ["red", "green"]}}
    }

    async def read_plate(self, plate_format: int | None = None, channels: list[str] | None = None) -> int:
        return plate_format or 384

    async def plate_loaded(self) -> bool:
        return True


async def test_leaving_the_parameter_out_and_giving_null_mean_the_same() -> None:
    device = SmallReader("r1")
    await device.connect()
    try:
        assert await device.invoke("read_plate", {}) == 384
        assert await device.invoke("read_plate", {"plate_format": None, "channels": None}) == 384
        assert await device.invoke("read_plate", {"plate_format": 1536, "channels": ["green"]}) == 1536
    finally:
        await device.disconnect()


async def test_values_outside_the_narrowed_set_are_still_refused() -> None:
    device = SmallReader("r1")
    await device.connect()
    try:
        with pytest.raises(InvalidParametersError, match="plate_format"):
            await device.invoke("read_plate", {"plate_format": 96})
        with pytest.raises(InvalidParametersError, match="channels"):
            await device.invoke("read_plate", {"channels": ["blue"]})
    finally:
        await device.disconnect()


def test_the_published_schema_shows_the_narrowed_values_and_keeps_null() -> None:
    schema = SmallReader("r1").commands["read_plate"].params["properties"]["plate_format"]
    branches = schema["anyOf"]
    assert {"type": "null"} in [{"type": b.get("type")} for b in branches if b.get("type") == "null"]
    numbers = next(b for b in branches if b.get("type") != "null")
    assert numbers["enum"] == [384, 1536]
    assert "enum" not in schema
