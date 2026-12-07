"""Generic drivers written as declarative driver files.

Each class here is loaded from a YAML file in ``definitions/`` by
:func:`labmux.declarative.load_driver_file`; the files are the drivers, and
they double as the worked examples of ``docs/declarative-drivers.md``.  They
are module attributes so that the registry can name them like any other
driver (``scpi.power_supply -> labmux.drivers.generic:ScpiPowerSupply``).

Neither has been run against a real instrument (``maturity: experimental``):
read the ``VERIFY`` comments in the files against your manual first.
"""

from __future__ import annotations

from importlib import resources

from labmux.declarative import load_driver_file
from labmux.device import Device

__all__ = ["NamurHotplateStirrer", "ScpiPowerSupply"]


def _load(filename: str) -> type[Device]:
    resource = resources.files("labmux.drivers").joinpath("definitions", filename)
    with resources.as_file(resource) as path:
        return load_driver_file(path)


#: A generic SCPI DC power supply (capability ``power_supply``).
ScpiPowerSupply: type[Device] = _load("scpi_power_supply.yaml")

#: A NAMUR hotplate stirrer such as the IKA RCT digital (``temperature_control`` + ``stirring``).
NamurHotplateStirrer: type[Device] = _load("namur_hotplate_stirrer.yaml")
