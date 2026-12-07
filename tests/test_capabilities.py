"""The standard capability library as a whole.

Each capability is a promise to every driver author and to every model that
reads it; these tests keep the library honest: every capability builds, obeys
the conventions with no findings at all, can be combined with every other one
on a single device, and is registered under its id.
"""

from __future__ import annotations

import doctest
import importlib
import json
import pkgutil
import re

import jsonschema
import pytest

import labmux.capabilities as library
from labmux._builtins import BUILTINS
from labmux.capabilities import STANDARD, types
from labmux.capability import Capability, capability_spec, is_capability_definition
from labmux.errors import InvalidParametersError
from labmux.lint import lint_capability, lint_library, standard_names
from labmux.model import Risk
from labmux.registry import Registry

_ID = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")


def _cap_id(cap: type) -> str:
    return str(vars(cap)["capability_id"])


def test_the_library_is_not_empty_and_has_no_duplicates() -> None:
    assert len(STANDARD) >= 25
    assert len(set(STANDARD)) == len(STANDARD)
    ids = [_cap_id(cap) for cap in STANDARD]
    assert len(set(ids)) == len(ids)


def test_every_capability_module_is_part_of_the_standard() -> None:
    """A capability file that STANDARD forgets would never be linted or registered."""
    defined = set()
    for info in pkgutil.iter_modules(library.__path__):
        module = importlib.import_module(f"labmux.capabilities.{info.name}")
        for name in getattr(module, "__all__", ()):
            obj = getattr(module, name)
            if isinstance(obj, type) and is_capability_definition(obj):
                defined.add(obj)
                assert getattr(library, name) is obj, f"{name} is not exported by labmux.capabilities"
    assert defined == set(STANDARD)


@pytest.mark.parametrize("cap", STANDARD, ids=_cap_id)
def test_capability_follows_the_conventions(cap: type[Capability]) -> None:
    spec = capability_spec(cap)
    assert _ID.match(spec.id)
    assert spec.description
    assert spec.title
    findings = lint_capability(cap, library=STANDARD)
    assert findings == [], "\n".join(str(f) for f in findings)


@pytest.mark.parametrize("cap", STANDARD, ids=_cap_id)
def test_capability_spec_is_valid_json_and_json_schema(cap: type[Capability]) -> None:
    spec = capability_spec(cap)
    document = json.loads(json.dumps(spec.to_dict(), allow_nan=False))
    assert document["id"] == spec.id
    for command in spec.commands.values():
        jsonschema.Draft202012Validator.check_schema(command.params)
        assert command.params.get("type") == "object"
        if command.result is not None:
            jsonschema.Draft202012Validator.check_schema(command.result)
        assert command.description, f"{spec.id}.{command.name} has no description"
        # Stop commands must always be available: cheap, parameterless, never held back.
        if command.stop:
            assert not command.params.get("properties"), f"{spec.id}.{command.name} takes parameters"
            assert command.risk <= Risk.LOW
    for prop in spec.properties.values():
        jsonschema.Draft202012Validator.check_schema(prop.schema)
        assert prop.description, f"{spec.id}.{prop.name} has no description"


@pytest.mark.parametrize("cap", STANDARD, ids=_cap_id)
def test_capability_text_is_plain_ascii(cap: type[Capability]) -> None:
    """Descriptions are shown in terminals, logs and prompts of every kind."""
    text = json.dumps(capability_spec(cap).to_dict(), ensure_ascii=False)
    odd = sorted({ch for ch in text if ord(ch) > 126})
    assert not odd, f"non-ASCII characters in {_cap_id(cap)}: {odd}"


def test_the_library_is_consistent_as_a_whole() -> None:
    findings = lint_library(STANDARD)
    assert findings == [], "\n".join(str(f) for f in findings)


def test_names_are_unique_across_the_library() -> None:
    """One name, one meaning: a capability lists only its own members, and no two share one."""
    names = standard_names(STANDARD)
    total = sum(len(capability_spec(cap).commands) + len(capability_spec(cap).properties) for cap in STANDARD)
    assert len(names) == total


def test_every_capability_can_be_combined_with_every_other() -> None:
    """Any set of capabilities may end up on one device: one class can inherit them all."""
    leaves = [cap for cap in STANDARD if not any(o is not cap and issubclass(o, cap) for o in STANDARD)]
    everything = type("Everything", tuple(leaves), {"__doc__": "Claims every capability."})
    claimed = {vars(base)["capability_id"] for base in everything.__mro__ if is_capability_definition(base)}
    assert claimed == {_cap_id(cap) for cap in STANDARD}


def test_the_registry_knows_every_capability_by_id() -> None:
    table = BUILTINS["capabilities"]
    assert set(table) == {_cap_id(cap) for cap in STANDARD}
    registry = Registry(load_entry_points=False)
    for cap in STANDARD:
        assert registry.get("capabilities", _cap_id(cap)) is cap


def test_at_least_one_command_needs_a_person_by_default() -> None:
    """A library in which nothing is risky would mean the risk levels were not thought about."""
    risks = {c.risk for cap in STANDARD for c in capability_spec(cap).commands.values()}
    assert Risk.SAFE in risks and Risk.LOW in risks and Risk.MODERATE in risks and Risk.HIGH in risks


def test_well_helpers() -> None:
    assert doctest.testmod(types).failed == 0
    assert types.plate_wells(96)[0] == "A1" and types.plate_wells(96)[-1] == "H12"
    assert len(types.plate_wells(1536)) == 1536 and types.plate_wells(1536)[-1] == "AF48"
    assert types.check_wells(["A1", "H12"], 96) == ["A1", "H12"]
    with pytest.raises(InvalidParametersError, match="no well H13"):
        types.check_wells(["H13"], 96)
    with pytest.raises(InvalidParametersError, match="not a well name"):
        types.well_position("1A")
    with pytest.raises(InvalidParametersError, match="not a supported plate format"):
        types.plate_wells(100)
    for layout, (rows, columns) in types.PLATE_LAYOUTS.items():
        assert rows * columns == layout
        last = types.plate_wells(layout)[-1]
        assert types.well_position(last) == (rows - 1, columns - 1)


def _unbounded(node: object, path: str, defs: dict[str, object]) -> list[str]:
    """Paths in a parameter schema where one value can be arbitrarily large."""
    if not isinstance(node, dict):
        return []
    if "$ref" in node:
        return _unbounded(defs.get(str(node["$ref"]).rsplit("/", 1)[-1]), path, defs)
    out: list[str] = []
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in node.get(key, ()):
            out += _unbounded(branch, path, defs)
    kind = node.get("type")
    closed = "enum" in node or "const" in node
    if kind == "string" and not closed and "maxLength" not in node and "pattern" not in node:
        out.append(path)
    elif kind == "array":
        out += [] if "maxItems" in node else [path]
        out += _unbounded(node.get("items"), f"{path}[]", defs)
    elif kind == "object":
        extra = node.get("additionalProperties")
        if extra not in (None, False) and "maxProperties" not in node:
            out.append(path)
        for name, sub in (node.get("properties") or {}).items():
            out += _unbounded(sub, f"{path}.{name}", defs)
        if isinstance(extra, dict):
            out += _unbounded(extra, f"{path}{{}}", defs)
    elif (
        kind is None
        and not closed
        and not any(k in node for k in ("anyOf", "oneOf", "allOf"))
        # Untyped (a program's setting): bounded only if it can be neither text nor a container.
        and ("maxLength" not in node or node.get("not") != {"type": ["object", "array"]})
    ):
        out.append(path)
    return out


def test_d7_no_parameter_of_a_standard_capability_takes_unbounded_text() -> None:
    """An accepted call goes into the audit log whole, so every value a caller sends has a size limit."""
    found = []
    for cap in STANDARD:
        spec = capability_spec(cap)
        for name, command in spec.commands.items():
            defs = command.params.get("$defs", {})
            for param, node in command.params.get("properties", {}).items():
                found += [f"{spec.id}.{name}.{p}" for p in _unbounded(node, param, defs)]
    assert found == []


def test_d7_a_label_of_63000_characters_or_a_nested_setting_is_refused() -> None:
    from labmux.capabilities.liquid_handling import LiquidHandling
    from labmux.capabilities.program_run import ProgramRun

    load = capability_spec(LiquidHandling).commands["load_labware"].params
    validator = jsonschema.Draft202012Validator(load)
    assert validator.is_valid({"slot": "1", "labware_type": "plate_96_flat_360ul", "labware_id": "P-1"})
    assert not validator.is_valid(
        {"slot": "1", "labware_type": "plate_96_flat_360ul", "labware_id": "x" * 63_000}
    )
    start = jsonschema.Draft202012Validator(capability_spec(ProgramRun).commands["start_program"].params)
    assert start.is_valid({"program_name": "wash", "parameters": {"cycles": 3, "soak": True, "valve": "A"}})
    for settings in (
        {"cycles": [1] * 10},
        {"cycles": {"a": 1}},
        {"note": "x" * 201},
        {f"k{i}": 1 for i in range(51)},
    ):
        assert not start.is_valid({"program_name": "wash", "parameters": settings}), settings
    assert not start.is_valid({"program_name": "w" * 201})
