"""What a simulated instrument takes from its driver's declarations.

Several simulators size their model from what the driver says about the
instrument: a dispenser has as many reagent lines as ``channel_index`` allows,
a mass-flow controller's full scale is the top of ``flow_rate_sccm``, an
imager offers the objectives its driver lists.  For a generic twin
(:mod:`labmux.sim.twin`) that is the only knowledge there is.

Both helpers read the *class's* declaration - the capability's schema and the
driver's ``limits`` - and never a lab's narrowing of the device.  A site limit
is a policy that the lab enforces before any call reaches the device; if the
simulator followed it, a safety limit on the focus drive would move the
simulated plate, and a cap on a supply's voltage would change its rating.  So
the simulated instrument is the one its driver describes, whatever the lab
allows of it.

Parameters that a simulator narrows in ``setup`` from its own options are its
own business and not seen here; such simulators read their options first.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from typing import Any

from labmux.capability import class_interface
from labmux.errors import ConfigurationError
from labmux.schema import narrow_params

__all__ = ["driver_limit", "driver_param"]


def driver_limit(device: object, command: str, param: str) -> Mapping[str, Any]:
    """The limit the device's class declares for one parameter of a command (empty if there is none).

    The narrowing alone, as the driver wrote it (``{"max": 16}``,
    ``{"allowed": [...]}``), for a simulator that sizes its model from it.
    """
    limits = getattr(type(device), "limits", None)
    per_command = limits.get(command) if isinstance(limits, Mapping) else None
    limit = per_command.get(param) if isinstance(per_command, Mapping) else None
    return limit if isinstance(limit, Mapping) else {}


def driver_param(device: object, command: str, param: str) -> dict[str, Any]:
    """One parameter as the device's class declares it: its non-null branch, or ``{}``.

    The capability's schema for the parameter narrowed by the class's
    ``limits`` - so a parameter the driver does not narrow keeps the
    capability's own bounds (every plate format, the whole focus range).
    """
    cls = type(device)
    try:
        binding = class_interface(cls).commands.get(command)
    except ConfigurationError:
        return {}
    if binding is None:
        return {}
    params: Mapping[str, Any] = binding.spec.params
    limits = getattr(cls, "limits", None)
    per_command = limits.get(command) if isinstance(limits, Mapping) else None
    if isinstance(per_command, Mapping) and per_command:
        # The class was checked when it was defined; should narrowing fail, keep the capability's bounds.
        with contextlib.suppress(ConfigurationError):
            params, _ = narrow_params(params, per_command, where=f"driver class {cls.__qualname__}")
    node = params.get("properties", {}).get(param, {})
    if not isinstance(node, Mapping):
        return {}
    for branch in (node, *node.get("anyOf", ())):
        if isinstance(branch, Mapping) and branch.get("type") not in (None, "null"):
            return {**branch, **({"enum": node["enum"]} if "enum" in node else {})}
    return dict(node)
