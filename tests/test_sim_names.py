"""Simulated capabilities must be combinable: no two of them may use the same private name.

A simulated instrument is one class with several simulator mixins as bases.
If two mixins both define ``_sim_advance`` or both keep ``sim_position``, the
one that comes first in the bases silently replaces the other's - the device
still passes its conformance check while one of its models stands still.
"""

from __future__ import annotations

import ast
import inspect
from collections import defaultdict

import pytest

from labmux.capability import capability_spec, is_capability_definition
from labmux.registry import Registry

#: Hooks that SimDevice calls on every mixin separately (it walks the MRO).
HOOKS = {"sim_init", "sim_stop", "sim_precheck", "sim_connect"}

#: State that several mixins share on purpose, and why.
SHARED_ON_PURPOSE = {
    # A plate reader with several read modes holds one plate.
    "sim_reader_plate_present",
    "sim_reader_plate_format",
}


def _simulators() -> dict[str, type]:
    registry = Registry(load_entry_points=False)
    return {name: registry.get("simulators", name) for name in registry.names("simulators")}


def _own_names(cls: type) -> set[str]:
    """Methods, class attributes and ``self.<name>`` state that this mixin's class body defines."""
    members: set[str] = set()
    for base in cls.__mro__:
        if is_capability_definition(base):
            spec = capability_spec(base)
            members |= set(spec.commands) | set(spec.properties)
    names = {
        name
        for name in vars(cls)
        if not (name.startswith("__") and name.endswith("__")) and name != "_abc_impl"
    }
    tree = ast.parse(inspect.getsource(inspect.getmodule(cls)))  # type: ignore[arg-type]
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls.__name__:
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Attribute)
                    and isinstance(sub.ctx, ast.Store)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id == "self"
                ):
                    names.add(sub.attr)
    annotations = set(getattr(cls, "__annotations__", {}))  # declarations of what SimDevice provides
    return names - members - HOOKS - annotations


def test_every_standard_capability_has_a_simulator() -> None:
    from labmux.capabilities import STANDARD

    assert sorted(_simulators()) == sorted(c.capability_id for c in STANDARD)


def test_no_two_simulators_use_the_same_private_name() -> None:
    owners: dict[str, list[type]] = defaultdict(list)
    for cls in _simulators().values():
        for name in _own_names(cls):
            owners[name].append(cls)
    clashes = {}
    for name, classes in owners.items():
        if name in SHARED_ON_PURPOSE:
            continue
        unrelated = [
            (a.__name__, b.__name__)
            for i, a in enumerate(classes)
            for b in classes[i + 1 :]
            if not (issubclass(a, b) or issubclass(b, a))
        ]
        if unrelated:
            clashes[name] = sorted({n for pair in unrelated for n in pair})
    assert not clashes, "simulator mixins that would overwrite each other when combined:\n" + "\n".join(
        f"  {name}: {', '.join(classes)}" for name, classes in sorted(clashes.items())
    )


@pytest.mark.parametrize("capability_id", sorted(_simulators()))
def test_state_and_helpers_carry_the_sim_prefix(capability_id: str) -> None:
    cls = _simulators()[capability_id]
    stray = sorted(n for n in _own_names(cls) if not n.lstrip("_").startswith("sim_"))
    assert not stray, f"{cls.__name__}: names without the sim_ prefix: {stray}"
