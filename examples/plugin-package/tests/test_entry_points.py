"""Installing the package is what registers its plugins: labmux finds each through its entry point."""

from __future__ import annotations

import pytest
from labmux.registry import Registry

PLUGINS = [
    ("capabilities", "acme_uv_exposure", "AcmeUvExposure"),
    ("simulators", "acme_uv_exposure", "SimAcmeUvExposure"),
    ("drivers", "acme.uv_chamber", "AcmeUvChamber"),
    ("safety_rules", "acme.uv_exposure_limit", "UvExposureLimit"),
    ("transports", "acme.pipe", "PipeTransport"),
    ("backends", "acme.status", "StatusBackend"),
]


@pytest.mark.parametrize(("group", "name", "class_name"), PLUGINS)
def test_labmux_finds_the_plugin(group: str, name: str, class_name: str) -> None:
    registry = Registry()
    assert registry.has(group, name), f"not installed? run: pip install -e '.[test]' ({group}: {name})"
    assert registry.get(group, name).__name__ == class_name
    origin = {plugin.name: plugin.origin for plugin in registry.plugins(group)}[name]
    assert origin.startswith("acme-labmux ")
    assert registry.problems == []
