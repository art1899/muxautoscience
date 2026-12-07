"""Generic twins: a stand-in for a real driver, built from its capabilities.

``simulate: true`` prefers a driver's own protocol emulator
(:meth:`labmux.device.Device.simulator`), which exercises the real driver
code.  A driver without one still gets a simulation: a *generic twin*, a
:class:`~labmux.sim.base.SimDevice` composed from the registered simulated
implementation of each capability the driver offers.

The twin's bases are those simulators in the order of their capability ids;
where one simulator extends another, only the more derived one is listed.

A twin has the driver's standard interface - the same capability commands
and properties, the same limits and risks - but knows nothing about the
instrument's quirks, and it lacks the driver's device-specific extension
commands.  It is for rehearsing a workflow, not for validating a driver.
"""

from __future__ import annotations

from typing import Any

from labmux.capability import class_interface
from labmux.device import Device
from labmux.model import Maturity
from labmux.registry import Registry
from labmux.registry import registry as default_registry
from labmux.sim.base import SimDevice

__all__ = ["build_twin"]

_cache: dict[tuple[type, int], tuple[type[SimDevice], list[str]]] = {}


def build_twin(
    driver_cls: type[Device], *, registry: Registry | None = None
) -> tuple[type[SimDevice], list[str]]:
    """Create the generic twin class of ``driver_cls``.

    Returns the class and a list describing what the real driver offers that
    the twin does not (empty when the twin covers everything).

    The twin is built from the driver *class*: its capabilities and the
    commands and properties its class declares.  Members that the driver
    adds at run time, in ``setup()`` from its options or from a file (data-
    driven drivers, bridges), need an instance - and an instance of the real
    driver is what a simulation must not need.  A twin therefore never has
    them; when that leaves it with nothing at all, the list says so.  Such a
    driver should simulate itself (``self_simulating``) or provide an
    emulator (``simulator()``).
    """
    reg = registry if registry is not None else default_registry
    key = (driver_cls, id(reg))
    if key in _cache:
        return _cache[key]

    real = class_interface(driver_cls)
    bases: list[type] = []
    missing: list[str] = []
    for cap_id in sorted(real.capabilities):
        if reg.has("simulators", cap_id):
            bases.append(reg.get("simulators", cap_id))
        else:
            missing.append(f"capability {cap_id!r} (no simulator registered)")
    # Capabilities build on each other (temperature control on temperature
    # sensing), and so do their simulators.  A simulator that another selected
    # one inherits from is already in the twin through it; listed as a base of
    # its own it is redundant at best, and ahead of its subclass it makes the
    # class impossible to create (no consistent method resolution order).
    distinct = list(dict.fromkeys(bases))
    bases = [
        base
        for base in distinct
        if not any(other is not base and issubclass(other, base) for other in distinct)
    ]

    real_commands = set(real.commands)
    real_properties = set(real.properties)

    real_capabilities = set(real.capabilities)

    def setup(self: Any) -> None:
        SimDevice.setup(self)
        # Offer exactly what the real driver offers, no more.  What a driver may
        # withdraw from itself (Device.remove_command) is narrower than this: the
        # real driver may lack an optional stop command, and a simulator may bring
        # a capability that the real driver does not claim at all.  Such members
        # are not withdrawn from an instrument, they never existed on it.
        for cap_id in [c for c in self._capabilities if c not in real_capabilities]:
            del self._capabilities[cap_id]
        self._required = {n: c for n, c in self._required.items() if c in real_capabilities}
        for name, spec in {**self.disabled_commands, **self.commands}.items():
            if name in real_commands:
                continue
            if spec.stop:
                self._commands.pop(name, None)
                self._disabled.pop(name, None)
            else:
                self.remove_command(name)
        for name in [n for n in self.properties if n not in real_properties]:
            self.remove_property(name)

    name = f"{driver_cls.__name__}Twin"
    description = (driver_cls.__doc__ or driver_cls.__name__).strip().split("\n\n")[0]
    namespace: dict[str, Any] = {
        "__doc__": f"Generic simulation of: {description}",
        "__module__": __name__,
        "driver": driver_cls.driver or f"{driver_cls.__module__}:{driver_cls.__qualname__}",
        "vendor": driver_cls.vendor,
        "model": driver_cls.model,
        "maturity": Maturity.SIMULATED,
        "setup": setup,
        "twin_of": driver_cls,
    }
    probe_cls: type[SimDevice] = type(name, (*bases, SimDevice), dict(namespace))
    have = class_interface(probe_cls)
    twin_commands = set(have.commands) & real_commands
    twin_properties = set(have.properties) & real_properties
    absent = sorted((real_commands - twin_commands) | (real_properties - twin_properties))
    for member in absent:
        binding = real.commands.get(member) or real.properties[member]
        owner = binding.spec.capability
        if owner is None:
            missing.append(f"device-specific {member!r}")
        elif reg.has("simulators", owner):
            missing.append(f"{owner}.{member}")
        # otherwise the whole capability was already reported above

    if not twin_commands and not twin_properties and driver_cls.setup is not Device.setup:
        missing.append(
            "everything the driver adds in setup() (a generic twin is built from the class and cannot "
            "see it; the driver needs a simulator() or self_simulating to be simulated)"
        )

    # The twin inherits the driver's own narrowing of its interface.
    namespace["limits"] = {c: v for c, v in driver_cls.limits.items() if c in twin_commands}
    namespace["risks"] = {c: v for c, v in driver_cls.risks.items() if c in twin_commands}
    namespace["escalations"] = {c: v for c, v in driver_cls.escalations.items() if c in twin_commands}
    namespace["unsupported_params"] = {
        c: v for c, v in driver_cls.unsupported_params.items() if c in twin_commands
    }
    namespace["twin_missing"] = frozenset(absent)
    twin_cls: type[SimDevice] = type(name, (*bases, SimDevice), namespace)
    _cache[key] = (twin_cls, missing)
    return twin_cls, missing
