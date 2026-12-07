"""Starting points for new drivers and capabilities: ``labmux new-driver`` and ``labmux new-capability``.

A driver author's first hour goes into boilerplate: which class to inherit
from, which methods a capability requires and with which signature, where the
entry point goes, how to test without the instrument.  This module writes
that hour out as files, taken from the capability definitions themselves, so
that nothing in a scaffold can drift from the standard:

* :func:`new_driver` writes a small installable package - ``pyproject.toml``
  with the ``labmux.drivers`` entry point, the driver module, a ``README.md``
  and a test that runs :func:`labmux.testing.check_driver` - or, with
  ``yaml=True``, one declarative driver file (``docs/declarative-drivers.md``).
  Every member of the chosen capabilities is there with its signature and its
  documentation; what is left to write is marked, never guessed: a Python
  method raises :class:`NotImplementedError` until it is written, a YAML
  mapping is a commented ``TODO``.
* :func:`new_capability` writes a capability module in the style of
  :mod:`labmux.capabilities` and a test that runs the capability lint.

The generated Python is meant to pass ``ruff check``, ``ruff format`` and
``mypy --strict`` as it stands, and a generated driver passes
``check_driver`` (with warnings: nothing can be run before there is a
simulator).  ``labmux check --driver <file>`` then lists exactly what is
unfinished: the methods that still raise :class:`NotImplementedError`, or the
members a YAML file does not map yet.

Nothing here has seen the instrument a driver is for.  The scaffold says so
(``maturity = Maturity.EXPERIMENTAL``) and leaves it to the author to keep
saying so until a person has run the driver at the bench.
"""

from __future__ import annotations

import contextlib
import enum
import inspect
import json
import re
import textwrap
import types
import typing
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from labmux.capability import capability_spec, is_capability_definition
from labmux.errors import ConfigurationError
from labmux.model import CapabilitySpec

__all__ = ["Scaffold", "capability_class", "new_capability", "new_driver", "unfinished_members"]

_DRIVER_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9][a-z0-9_]*)+$")
_CAPABILITY_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
#: Line length of the generated code (and of the ruff configuration written with it).
_LINE = 110
_INDENT = "    "


@dataclass(frozen=True)
class Scaffold:
    """What a scaffolding function wrote."""

    #: The directory the files are in (for a package: its root).
    root: Path
    #: Every file written, in the order written.
    files: tuple[Path, ...]
    #: The file to give ``labmux check --driver`` (drivers only).
    check_target: Path | None = None
    #: What to do next, one step per line, for a person.
    next_steps: tuple[str, ...] = ()


# -- names -----------------------------------------------------------------------------------------


def _camel(words: Iterable[str]) -> str:
    return "".join(word[:1].upper() + word[1:] for part in words for word in part.split("_") if word)


def _check_driver_name(name: str) -> None:
    if not isinstance(name, str) or not _DRIVER_NAME.match(name):
        raise ConfigurationError(
            f"{name!r} is not a usable driver name",
            hint="Use lowercase words separated by dots, starting with something you own, "
            "e.g. 'mylab.thermo_bath' or 'acme.tb100'.",
        )


def capability_class(cap_id: str, *, base_dir: str | Path | None = None) -> type:
    """The capability class that ``cap_id`` names, or an error that suggests the right reference.

    ``cap_id`` is a registered capability id (``temperature_control``) or,
    like every other reference in labmux, an import path
    (``acme_labmux.osmometry:AcmeOsmometry``) or a Python file and the class
    in it (``./acme_osmometry.py:AcmeOsmometry``, relative to ``base_dir``):
    a capability just written with ``labmux new-capability`` can be used
    before its package is installed.
    """
    import difflib

    from labmux.registry import registry, resolve_reference

    if ":" in cap_id:
        cls: Any = resolve_reference(cap_id, "capabilities", base_dir=Path(base_dir or "."))
        where = f"{cap_id!r} names {cls!r}, which"
    elif registry.has("capabilities", cap_id):
        cls = registry.get("capabilities", cap_id)
        where = f"{cap_id!r} is registered as a capability but"
    else:
        close = difflib.get_close_matches(cap_id, registry.names("capabilities"), n=3, cutoff=0.75)
        if close:
            hint = f"Did you mean {' or '.join(repr(c) for c in close)}?"
        else:
            file = Path(base_dir or ".") / f"{cap_id}.py"
            here = f"./{cap_id}.py:{_camel([cap_id])}" if file.is_file() else f"./{cap_id}.py:ClassName"
            hint = (
                f"A capability that is not part of the standard is used once the package that registers "
                f"it under the 'labmux.capabilities' entry point is installed (pip install -e .), or by "
                f"reference: --capability {here} (or package.module:ClassName). 'labmux spec' lists the "
                "standard capabilities, 'labmux plugins' every registered one."
            )
        raise ConfigurationError(f"there is no capability {cap_id!r}", hint=hint)
    if not is_capability_definition(cls):
        raise ConfigurationError(
            f"{where} is not a capability definition",
            hint="Name a subclass of labmux.capability.Capability that declares capability_id."
            if ":" in cap_id
            else "This is a mistake in the plugin that registers it.",
        )
    klass: type = cls
    return klass


def _capability_classes(ids: Sequence[str], base_dir: str | Path | None = None) -> list[type]:
    """The capability classes for ``ids``, in the order given, without repeats."""
    if not ids:
        raise ConfigurationError(
            "a driver needs at least one capability",
            hint="Give --capability ID (repeatable); 'labmux plugins --group capabilities' lists them.",
        )
    classes: list[type] = []
    for cap_id in ids:
        cls = capability_class(cap_id, base_dir=base_dir)
        if cls not in classes:
            classes.append(cls)
    # A capability that another chosen one extends is implied by it: listing it as a base too
    # would give the class an inconsistent method resolution order.
    return [c for c in classes if not any(o is not c and issubclass(o, c) for o in classes)]


def _members(classes: Sequence[type]) -> list[tuple[CapabilitySpec, type, list[str]]]:
    """``(spec, class, member names)`` for every capability the classes implement, base first."""
    seen: list[type] = []
    for cls in classes:
        for klass in reversed(cls.__mro__):
            if is_capability_definition(klass) and klass not in seen:
                seen.append(klass)
    out = []
    for klass in seen:
        spec = capability_spec(klass)
        out.append((spec, klass, [*spec.commands, *spec.properties]))
    return out


def _write(path: Path, text: str, force: bool, written: list[Path]) -> None:
    if path.exists() and not force:
        raise ConfigurationError(
            f"{path} exists already; nothing was written",
            hint="Choose another --out directory or name, or pass --force to overwrite.",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    written.append(path)


def _refuse_existing(paths: Iterable[Path], force: bool) -> None:
    """Fail before anything is written if any of ``paths`` exists (and ``force`` is off)."""
    if force:
        return
    for path in paths:
        if path.exists():
            raise ConfigurationError(
                f"{path} exists already; nothing was written",
                hint="Choose another --out directory or name, or pass --force to overwrite.",
            )


# -- Python source rendering -----------------------------------------------------------------------


class _Imports:
    """The imports a generated module needs, rendered in the order ruff's isort expects."""

    def __init__(self) -> None:
        self._stdlib: dict[str, set[str]] = {}
        self._third: dict[str, set[str]] = {}

    def add(self, module: str, name: str) -> str:
        root = module.split(".")[0]
        group = self._stdlib if root in ("collections", "typing", "types") else self._third
        group.setdefault(module, set()).add(name)
        return name

    def render(self) -> str:
        blocks = ["from __future__ import annotations"]
        for group in (self._stdlib, self._third):
            if group:
                lines = []
                for module, names in sorted(group.items()):
                    ordered = sorted(names, key=_isort_key)
                    line = f"from {module} import {', '.join(ordered)}"
                    if len(line) > _LINE:
                        line = f"from {module} import (\n" + "".join(f"    {n},\n" for n in ordered) + ")"
                    lines.append(line)
                blocks.append("\n".join(lines))
        return "\n\n".join(blocks)


def _isort_key(name: str) -> tuple[int, str]:
    # ruff's isort (force-sort-within-sections off, order-by-type on): CONSTANTS, Classes, functions.
    if name.isupper() and len(name) > 1:
        return (0, name)
    if name[:1].isupper():
        return (1, name)
    return (2, name)


def _public_module(cls: type) -> str:
    """Where to import ``cls`` from: ``labmux.capabilities`` when it is exported there.

    A class from a stand-alone file (``./acme_osmometry.py:AcmeOsmometry``) is
    imported by the file's name, as its siblings import it.
    """
    import sys

    import labmux.capabilities

    if getattr(labmux.capabilities, cls.__name__, None) is cls:
        return "labmux.capabilities"
    if _from_file(cls):
        return Path(str(getattr(sys.modules.get(cls.__module__), "__file__", "") or cls.__module__)).stem
    return cls.__module__


def _from_file(cls: type) -> bool:
    """Whether ``cls`` was loaded from a stand-alone Python file (see :func:`labmux.registry.load_python_file`)."""
    return cls.__module__.startswith("labmux_local_")


def _labmux_requirement() -> str:
    """``labmux`` pinned to the minor version this scaffold was written against (until 1.0 a minor
    version may change interfaces), as ``examples/plugin-package`` does."""
    from labmux import __version__

    major, minor = (int(part) for part in __version__.split(".")[:2])
    upper = f"{major}.{minor + 1}" if major == 0 else str(major + 1)
    return f"labmux>={major}.{minor},<{upper}"


def _distribution_of(cls: type) -> str | None:
    """The requirement of the installed distribution that provides ``cls`` (``None``: labmux, or none).

    A registered capability names its distribution in the registry
    (``acme-labmux 0.1.0``); a class given as ``package.module:Class`` is
    looked up by its top-level package.
    """
    from importlib import metadata

    from labmux.registry import registry

    for plugin in registry.plugins("capabilities"):
        if plugin.target == f"{cls.__module__}:{cls.__qualname__}":
            name, _, version = plugin.origin.partition(" ")
            if name in ("labmux", "runtime", "unknown") or not version:
                return None
            return f"{name}>={version}"
    top = cls.__module__.split(".")[0]
    if top == "labmux" or _from_file(cls):
        return None
    with contextlib.suppress(Exception):  # metadata of a broken installation: say nothing
        for dist in metadata.packages_distributions().get(top, []):
            if dist != "labmux":
                return f"{dist}>={metadata.version(dist)}"
    return None


def _type_source(tp: Any, imports: _Imports) -> str:
    """Source text of a type annotation, adding the imports it needs."""
    if tp is None or tp is type(None):
        return "None"
    if tp is Any:
        return imports.add("typing", "Any")
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Literal:
        return f"{imports.add('typing', 'Literal')}[{', '.join(_value_source(a) for a in args)}]"
    if origin is typing.Union or origin is types.UnionType:
        return " | ".join(_type_source(a, imports) for a in args)
    if origin is typing.Annotated:
        return _type_source(args[0], imports)
    if origin is not None:
        if origin in (list, dict, tuple, set, frozenset, type):
            head = str(origin.__name__)
        elif getattr(origin, "__module__", "") == "collections.abc":
            head = imports.add("collections.abc", str(origin.__name__))
        else:
            raise ConfigurationError(f"cannot write the type {tp!r} as source")
        if not args:
            return head
        inner = ", ".join("..." if a is Ellipsis else _type_source(a, imports) for a in args)
        return f"{head}[{inner}]"
    if isinstance(tp, type):
        if tp.__module__ == "builtins":
            return tp.__name__
        if tp.__module__ == "collections.abc":
            return imports.add("collections.abc", tp.__name__)
        return imports.add(_public_module(tp), tp.__name__)
    raise ConfigurationError(f"cannot write the type {tp!r} as source")


def _value_source(value: Any) -> str:
    """A default or literal value as source, in the form ruff format leaves as it is."""
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, enum.Enum):
        return f"{type(value).__name__}.{value.name}"
    raise ConfigurationError(f"cannot write the default value {value!r} as source")


def _fill(text: str, indent: str) -> str:
    """``text`` with each paragraph wrapped to fit the generated code's lines at ``indent``."""
    width = _LINE - len(indent) - 10
    return "\n\n".join(textwrap.fill(" ".join(p.split()), width) for p in text.strip().split("\n\n"))


def _docstring(text: str, indent: str, *, wrap: bool = True) -> str:
    """A triple-quoted docstring at ``indent``, as ruff format would leave it.

    With ``wrap`` each paragraph is filled to the line length; without it the
    text keeps its lines (documentation copied from a capability).
    """
    if wrap:
        text = _fill(text, indent)
    text = text.strip().replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    lines = text.splitlines()
    if len(lines) == 1 and not text.endswith('"'):
        return f'{indent}"""{text}"""'
    body = "\n".join(f"{indent}{line}".rstrip() for line in lines[1:])
    return f'{indent}"""{lines[0]}\n{body}\n{indent}"""'


def _signature(name: str, params: Sequence[str], returns: str, indent: str) -> str:
    """``async def name(self, ...) -> returns:``, wrapped the way ruff format wraps it."""
    one_line = f"{indent}async def {name}({', '.join(['self', *params])}) -> {returns}:"
    if len(one_line) <= _LINE:
        return one_line
    inner = indent + _INDENT
    lines = [f"{indent}async def {name}(", f"{inner}self,"]
    lines += [f"{inner}{param}," for param in params]
    lines.append(f"{indent}) -> {returns}:")
    return "\n".join(lines)


def _class_line(name: str, bases: Sequence[str]) -> str:
    """``class name(bases):``, wrapped the way ruff format wraps it when it is too long for one line."""
    one_line = f"class {name}({', '.join(bases)}):"
    if len(one_line) <= _LINE:
        return one_line
    together = f"{_INDENT}{', '.join(bases)}"
    if len(together) <= _LINE:
        return f"class {name}(\n{together}\n):"
    return f"class {name}(\n" + "".join(f"{_INDENT}{base},\n" for base in bases) + "):"


def _method(
    klass: type, name: str, imports: _Imports, *, driver: str, required: bool, cap_id: str, kind: str
) -> str:
    """One driver method that implements ``klass.name``: signature and documentation copied, body to write."""
    stub = inspect.unwrap(vars(klass)[name])
    hints = typing.get_type_hints(stub)
    params = []
    for param in list(inspect.signature(stub).parameters.values())[1:]:
        text = f"{param.name}: {_type_source(hints[param.name], imports)}"
        if param.default is not param.empty:
            text += f" = {_value_source(param.default)}"
        params.append(text)
    returns = _type_source(hints.get("return"), imports)
    doc = inspect.getdoc(stub) or ""
    where = f"{cap_id}.{name}"
    note = (
        f"Implements {kind} {where} ({'required' if required else 'optional'}). "
        "The capability's documentation above is the contract."
    )
    if not required:
        note += " Optional: delete this method if the instrument cannot do it."
    indent = _INDENT
    body = indent * 2 + f'raise NotImplementedError("{driver}: {name} is not written yet")'
    return "\n".join(
        [
            _signature(name, params, returns, indent),
            _docstring(f"{doc}\n\n{_fill(note, indent * 2)}", indent * 2, wrap=False),
            body,
        ]
    )


# -- Python driver package -------------------------------------------------------------------------

_RUFF_CONFIG = """\
[tool.ruff]
line-length = 110
target-version = "py311"
src = ["src", "tests"]

[tool.ruff.lint]
select = ["E", "F", "W", "I", "B", "UP", "N", "SIM", "RUF", "ASYNC", "PT", "C4", "PIE", "RET", "TID"]
ignore = ["E501", "RET504", "RUF012"]

[tool.ruff.lint.isort]
known-third-party = ["labmux"]

[tool.mypy]
python_version = "3.11"
strict = true
files = ["src", "tests"]

[tool.pytest.ini_options]
testpaths = ["tests"]
filterwarnings = ["error"]
"""


def _driver_module(
    name: str,
    class_name: str,
    classes: Sequence[type],
    members: Sequence[tuple[CapabilitySpec, type, list[str]]],
) -> str:
    imports = _Imports()
    imports.add("collections.abc", "Mapping")
    imports.add("typing", "Any")
    imports.add("typing", "ClassVar")
    imports.add("pydantic", "BaseModel")
    imports.add("pydantic", "ConfigDict")
    imports.add("labmux", "Device")
    imports.add("labmux", "Maturity")
    imports.add("labmux.transports", "BaseTransport")
    imports.add("labmux.transports", "StreamTransport")
    bases = [imports.add(_public_module(c), c.__name__) for c in classes]

    methods: list[str] = []
    narrow: list[str] = []
    for spec, klass, names in members:
        for member in names:
            is_command = member in spec.commands
            methods.append(
                _method(
                    klass,
                    member,
                    imports,
                    driver=name,
                    required=member in spec.required,
                    cap_id=spec.id,
                    kind="command" if is_command else "property",
                )
            )
            if not is_command:
                continue
            command = spec.commands[member]
            if command.read_only or command.stop:
                continue
            # One entry per command, with every parameter in it: two entries for one command
            # would be the same dictionary key twice, and the first limit would be lost.
            ranged = [
                f'"{param}": {{"min": ..., "max": ...}}'
                for param, node in command.params.get("properties", {}).items()
                if isinstance(node, dict) and node.get("x-unit") not in (None, "s", "1")
            ]
            if len(ranged) == 1:
                narrow.append(f'        # "{member}": {{{ranged[0]}}},')
            elif ranged:
                narrow.append(f'        # "{member}": {{')
                narrow += [f"        #     {entry}," for entry in ranged]
                narrow.append("        # },")

    cap_ids = ", ".join(spec.id for spec, _, _ in members)
    options = f"{class_name}Options"
    limits = "\n".join(narrow) if narrow else "        # nothing to narrow in these capabilities"
    head = f'''"""labmux driver {name}: {cap_ids}.

Generated by ``labmux new-driver``; edit it into the driver of your instrument.
Every method below raises NotImplementedError until it is written, and
``labmux check --driver <this file>`` lists the ones that are left.  Keep
``maturity = Maturity.EXPERIMENTAL`` until a person has run the driver on the
real instrument and checked what it does.

How a driver is put together: the docstring of :class:`labmux.device.Device`
(the class attributes and hooks) and of each capability (the contract of
every command and property).  A driver that talks to its instrument over a
serial line or a socket uses ``self.transport`` (a :class:`StreamTransport`:
``await self.transport.ask("CMD?")``).
"""'''
    lines = [
        head,
        "",
        imports.render(),
        "",
        f'__all__ = ["{class_name}", "{options}"]',
        "",
        "",
        f"class {options}(BaseModel):",
        _docstring(
            "Settings a lab configuration gives this driver under ``options:``.\n\n"
            "Add a field for each setting the instrument needs and that the driver cannot ask it for "
            "(a syringe's diameter, a channel count).  Fields without a default must be given in every "
            "lab configuration; ``labmux check --driver`` takes them as ``--option KEY=VALUE``.",
            _INDENT,
        ),
        "",
        '    model_config = ConfigDict(extra="forbid")',
        "",
        "",
        _class_line(class_name, ["Device", *bases]),
        _docstring(
            "TODO: what the instrument is, in one sentence. Experimental: not yet run on the instrument.\n\n"
            "TODO: what operators and models should know about it: what it can and cannot do, "
            "and how it behaves when stopped.  The first paragraph is how the device is described "
            "to them.\n\n"
            "Rules for the code below (``labmux.device.Device`` says more): a command that runs for "
            "a while and notices that it was stopped from elsewhere (its capability's stop command, "
            "``stop()``, the stop key on the instrument) raises ``labmux.errors.CommandStoppedError``, "
            "so that its job ends as stopped and not as failed.  An optional member that this "
            "particular instrument cannot provide (by its options) is withdrawn in ``setup()`` with "
            "``self.remove_command(name)`` or ``self.remove_property(name)``; a driver never touches "
            "the private attributes of ``Device``.",
            _INDENT,
        ),
        "",
        f'    driver = "{name}"',
        '    vendor = "TODO"',
        '    model = "TODO"',
        "    maturity = Maturity.EXPERIMENTAL",
        "    #: How the instrument is connected: a byte stream (serial, TCP, VISA).  Use None for a driver",
        "    #: that wraps a vendor SDK, or 'http' for an instrument with a web API.",
        '    transport_kind = "stream"',
        "    #: TODO: the connection settings from the manual (a site's transport section wins).",
        "    transport_defaults: ClassVar[Mapping[str, Any]] = {",
        '        "baudrate": 9600,',
        '        "write_termination": "\\r\\n",',
        '        "read_termination": "\\r\\n",',
        "    }",
        "    #: TODO: narrow each setpoint to what this instrument can really do (the manual's ranges).",
        "    #: A limit can only narrow the capability's range: a wider one is refused when the class is",
        "    #: defined, and a limit that excludes a parameter's default makes that parameter required.",
        "    limits: ClassVar[Mapping[str, Mapping[str, Mapping[str, Any]]]] = {",
        limits,
        "    }",
        f"    Options: ClassVar[type[BaseModel]] = {options}",
        "",
        f"    options: {options}",
        "    transport: StreamTransport",
        "",
        "    @classmethod",
        "    def simulator(cls, options: BaseModel) -> BaseTransport | None:",
        _docstring(
            "A transport that behaves like the instrument, so that the driver runs without it.\n\n"
            "Return ``EmulatedTransport(MyEmulator())`` with a small emulator of the protocol (see "
            "``labmux.transports.LineEmulator``): then ``simulate: true`` runs this driver's own code, "
            "and ``labmux check --driver`` exercises it.  ``None`` means there is none yet.",
            _INDENT * 2,
        ),
        "        return None",
        "",
        "    async def on_connect(self) -> None:",
        _docstring(
            "Identify the instrument and refuse to go on if it is not the one this driver is for.\n\n"
            "TODO: ask the instrument who it is (e.g. ``await self.transport.ask('*IDN?')``) and raise "
            "``labmux.errors.IdentityMismatchError`` if the answer does not fit.",
            _INDENT * 2,
        ),
        "",
        "    async def identify(self) -> dict[str, Any]:",
        _docstring(
            "What the instrument says about itself (serial number, firmware), shown to operators "
            "and matched against the lab configuration's ``identity:``.",
            _INDENT * 2,
        ),
        "        return {}",
        "",
        "    async def stop(self) -> None:",
        _docstring(
            "Bring the instrument to its safe state, as fast as is safe.\n\n"
            "Called on an emergency stop, when the device is stopped and when a command is cut "
            "short.  Read the docstring of ``labmux.device.Device.stop`` before writing it: it must "
            "be idempotent, must not wait for the instrument to finish, and must not depend on the "
            "command it interrupts.  It can be called several times for one incident, two calls "
            "can overlap, and it can come right after an exchange that was cut short: each call "
            "sends the stop again and none waits for another.  The lab gives it "
            "``self.stop_timeout_s`` seconds, then cancels it; let the cancellation pass.",
            _INDENT * 2,
        ),
        f'        raise NotImplementedError("{name}: stop is not written yet")',
    ]
    for method in methods:
        lines += ["", method]
    return "\n".join(lines) + "\n"


def _driver_pyproject(
    name: str, dist: str, package: str, class_name: str, cap_ids: str, requires: Sequence[str] = ()
) -> str:
    dependencies = ", ".join(json.dumps(r) for r in [_labmux_requirement(), *requires])
    return f'''[build-system]
requires = ["hatchling>=1.26"]
build-backend = "hatchling.build"

[project]
name = "{dist}"
version = "0.1.0"
description = "labmux driver {name} ({cap_ids}). Experimental."
readme = "README.md"
requires-python = ">=3.11"
dependencies = [{dependencies}]

[project.optional-dependencies]
test = ["pytest>=8", "anyio>=4"]

# This makes 'driver: {name}' work in every lab configuration once the package is installed.
[project.entry-points."labmux.drivers"]
"{name}" = "{package}.driver:{class_name}"

[tool.hatch.build.targets.wheel]
packages = ["src/{package}"]

{_RUFF_CONFIG}'''


def _driver_readme(name: str, dist: str, package: str, class_name: str, cap_ids: str) -> str:
    return f"""# {dist}

A labmux driver for TODO (vendor, model): `{name}`, implementing {cap_ids}.

**Status: experimental.** Written from the manual; it has not been run on the instrument. Say so
here until a person has run it at the bench and checked what it does.

## Use

```sh
pip install -e .
```

Then, in a lab configuration:

```yaml
devices:
  bath_1:
    driver: {name}
    transport: {{type: serial, port: /dev/ttyUSB0}}
```

## Develop

1. Write each method of `src/{package}/driver.py` that raises `NotImplementedError`, and `stop()`.
2. `labmux check --driver src/{package}/driver.py` lists what is still unfinished and runs the
   conformance checks (`labmux.testing.check_driver`).
3. Write a small emulator of the instrument's protocol and return it from `simulator()`: then the
   checks run your driver's code without the instrument, and so does `simulate: true`.
4. `pytest` runs the same checks.
5. With the instrument attached and a lab configuration that names it:
   `labmux check -c lab.yaml --driver {name} --connect` connects, identifies it and reads its
   properties once. No command is sent, but `on_connect()` runs: if connecting acts on the
   instrument (homing, writing settings), say so in `connect_effects`, which is shown before
   anyone connects.
"""


def _driver_test(name: str, package: str, class_name: str) -> str:
    return f'''"""Conformance checks of {name}: ``labmux.testing.check_driver`` against the driver's simulation."""

from __future__ import annotations

import pytest
from labmux.testing import check_driver

from {package} import {class_name}

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_conforms() -> None:
    # Give parameters for the commands that act once there is a simulator, e.g.
    # exercise={{"set_temperature": {{"temperature_c": 37.0}}}}.
    report = await check_driver({class_name})
    assert report.ok, report.summary()
'''


def _yaml_outline(members: Sequence[tuple[CapabilitySpec, type, list[str]]]) -> tuple[list[str], list[str]]:
    """Commented outlines of the commands and properties, as lines for the ``commands:`` and ``properties:`` sections."""
    from labmux.declarative import capability_outline

    commands: list[str] = []
    properties: list[str] = []
    for spec, _klass, _names in members:
        outline = capability_outline(spec.id).splitlines()
        # capability_outline covers the extended capabilities too; keep this capability's own part.
        start = next((i for i, line in enumerate(outline) if line.startswith(f"{spec.id} (")), 0)
        own: list[str] = []
        for line in outline[start + 1 :]:
            if line and not line.startswith(" "):
                break
            own.append(line)
        # One block per member: what the capability says, then the mapping to write.
        blocks: list[tuple[list[str], list[str]]] = []
        for line in own:
            stripped = line.strip()
            kind, _, rest = stripped.partition(" ")
            if kind in ("command", "property"):
                member = rest.split()[0].rstrip(":")
                example = (
                    [f"  # {member}:", '  #   query: "TODO {...}"', '  #   expect: "TODO"']
                    if kind == "command"
                    else [f"  # {member}:", '  #   query: "TODO?"']
                )
                blocks.append(
                    (commands if kind == "command" else properties, [f"  # TODO {spec.id}.{rest}", *example])
                )
            elif blocks and stripped and not stripped.startswith("extends:"):
                target, block = blocks[-1]
                head = len(block) - (3 if target is commands else 2)
                block.insert(head, f"  #     {stripped}")
        for target, block in blocks:
            target += block
    return commands, properties


def _yaml_driver(
    name: str, members: Sequence[tuple[CapabilitySpec, type, list[str]]], cap_ids: list[str]
) -> str:
    commands, properties = _yaml_outline(members)
    first = commands[0] if commands else ""
    example = ""
    if first:
        example = first.split(".", 1)[1].split()[0] if "." in first else ""
    lines = [
        "# labmux-driver",
        f"# {name}: a declarative driver, generated by 'labmux new-driver --yaml'.",
        "#",
        "# What is left to write is marked TODO. 'labmux check --driver <this file>' lists every",
        "# member that is not mapped yet, with its line; docs/declarative-drivers.md describes every key.",
        "# Keep the maturity experimental until a person has run the file on the real instrument.",
        "labmux_driver: 1",
        f"driver: {name}",
        "vendor: TODO",
        "model: TODO",
        "description: >-",
        "  TODO: what the instrument is, in one sentence. Written from the manual and not yet run",
        "  against the instrument.",
        "transport:",
        "  types: [serial, tcp]           # a lab choosing another type is refused; remove the line to allow any",
        '  defaults: {baudrate: 9600, write_termination: "\\r\\n", read_termination: "\\r\\n"}  # TODO: from the manual',
        "# TODO: what to ask on connect, and what the answer must look like:",
        "# identify:",
        '#   query: "*IDN?"',
        '#   parse: "ACME,{model},{serial},{firmware}"',
        f"capabilities: [{', '.join(cap_ids)}]",
        "",
        "# Each command of the capabilities -> the lines to send. Replace {} by the mappings.",
        "commands: {}",
        *commands,
        "",
        "# Each property -> the query that reads it. Replace {} by the mappings.",
        "properties: {}",
        *properties,
        "",
        "# TODO: the steps that bring the instrument to its safe state (emergency stop, cancelled jobs).",
        "# A file whose commands act on the instrument must have them, e.g. [{query: 'STOP', expect: 'OK'}].",
        "stop: []",
        "",
        "# TODO: the manual's example exchanges, replayed by 'labmux check --driver' without the instrument.",
        "checks: []",
        *(
            [
                "# - call: " + example,
                "#   params: {}",
                '#   exchange: [["TODO", "OK"]]',
            ]
            if example
            else []
        ),
    ]
    return "\n".join(lines) + "\n"


def new_driver(
    name: str,
    capabilities: Sequence[str],
    *,
    out: str | Path = ".",
    yaml: bool = False,
    force: bool = False,
) -> Scaffold:
    """Write the starting point of a driver for ``capabilities``.

    :param name: the driver's registry name, e.g. ``"acme.thermo_bath"``.
    :param capabilities: capability ids, e.g. ``["temperature_control", "stirring"]``, or
        references to capability classes (``package.module:Class``,
        ``./file.py:Class`` relative to the working directory): see
        :func:`capability_class`.  The generated ``pyproject.toml`` depends on
        the distribution that provides each capability that is not labmux's.
    :param out: the directory to write into (created if needed).  A Python
        driver becomes a package directory in it; a YAML driver one file.
    :param yaml: write a declarative driver file instead of Python.
    :param force: overwrite files that exist.  Without it nothing is written
        if any of the files exists.
    :raises ConfigurationError: a name or capability that is not usable, or
        files in the way.
    """
    _check_driver_name(name)
    classes = _capability_classes(list(capabilities), base_dir=Path.cwd())
    members = _members(classes)
    cap_ids = [vars(c)["capability_id"] for c in classes]
    base = Path(out)
    words = name.split(".")
    written: list[Path] = []
    if yaml:
        path = base / f"{'_'.join(words)}.yaml"
        _refuse_existing([path], force)
        _write(path, _yaml_driver(name, members, cap_ids), force, written)
        return Scaffold(
            root=base,
            files=tuple(written),
            check_target=path,
            next_steps=(
                f"edit {path}: map every member marked TODO, the stop steps and the checks",
                f"labmux check --driver {path}",
            ),
        )
    package = "_".join(words)
    dist = "-".join(w.replace("_", "-") for w in words)
    class_name = _camel(words)
    root = base / dist
    module_path = root / "src" / package / "driver.py"
    requires = list(dict.fromkeys(r for r in map(_distribution_of, classes) if r))
    files = {
        root / "pyproject.toml": _driver_pyproject(
            name, dist, package, class_name, ", ".join(cap_ids), requires
        ),
        root / "README.md": _driver_readme(name, dist, package, class_name, ", ".join(cap_ids)),
        root / "src" / package / "__init__.py": (
            f'"""labmux driver {name}."""\n\n'
            "from __future__ import annotations\n\n"
            f"from {package}.driver import {class_name}, {class_name}Options\n\n"
            f'__all__ = ["{class_name}", "{class_name}Options"]\n'
        ),
        root / "src" / package / "py.typed": "",
        module_path: _driver_module(name, class_name, classes, members),
        root / "tests" / "test_driver.py": _driver_test(name, package, class_name),
    }
    _refuse_existing(files, force)
    for path, text in files.items():
        _write(path, text, force, written)
    return Scaffold(
        root=root,
        files=tuple(written),
        check_target=module_path,
        next_steps=(
            *(
                f"the driver imports {c.__name__} from {_public_module(c)}.py, which nothing installs yet: "
                f"package it with its 'labmux.capabilities' entry point, pip install -e it, and add that "
                f"package to 'dependencies' in {root / 'pyproject.toml'}"
                for c in classes
                if _from_file(c)
            ),
            f"write the methods of {module_path} that raise NotImplementedError, and stop()",
            f"labmux check --driver {module_path}",
            f"cd {root} && pip install -e '.[test]' && pytest",
        ),
    )


# -- capability ------------------------------------------------------------------------------------


def new_capability(name: str, *, out: str | Path = ".", force: bool = False) -> Scaffold:
    """Write a capability module in the house style, and a test that runs the capability lint.

    :param name: the capability id, e.g. ``"plasma_etching"`` (lowercase, underscores).
    :param out: the directory to write into (created if needed).
    :param force: overwrite files that exist.
    """
    from labmux.registry import registry

    if not isinstance(name, str) or not _CAPABILITY_NAME.match(name):
        raise ConfigurationError(
            f"{name!r} is not a usable capability id",
            hint="Use lowercase letters, digits and underscores, starting with a letter, "
            "e.g. 'plasma_etching'.",
        )
    if registry.has("capabilities", name):
        raise ConfigurationError(
            f"there is a capability {name!r} already",
            hint="Implement that one, or choose a name that says what is different.",
        )
    class_name = _camel([name])
    base = Path(out)
    module = base / f"{name}.py"
    test = base / f"test_{name}.py"
    _refuse_existing([module, test], force)
    start = f"start_{name}"
    stop = f"stop_{name}"
    active = f"{name}_active"
    source = f'''"""The {name} capability.

Generated by ``labmux new-capability``.  A capability is a promise to every
driver author and to every model that reads it, so write it for both: what
each command does, in which unit, within which range, how risky it is, and
how it is stopped.  ``labmux.capabilities`` has the standard ones to copy
from; ``labmux.lint.lint_capability`` (run by the test next to this file)
keeps the conventions.  Capability methods have a docstring and no body: the
driver implements them.  For mypy, switch off ``empty-body`` for this module,
as labmux does for its own capabilities.

To make it available to lab configurations, register it in your package's
``pyproject.toml``::

    [project.entry-points."labmux.capabilities"]
    {name} = "your_package.{name}:{class_name}"
"""

from __future__ import annotations

from typing import Annotated

from labmux.capability import Capability, Q, command, prop
from labmux.model import Risk

__all__ = ["{class_name}"]


class {class_name}(Capability):
    """TODO: what instruments with this capability do, in one sentence.

    TODO: the model a reader needs - what the commands do to the instrument
    and the sample, what a stop leaves behind, which states there are.

    Driver authors: TODO - what to narrow (``limits``), when to raise the
    risk (``risks``), what ``stop()`` must do.
    """

    capability_id = "{name}"

    @command(risk=Risk.MODERATE, long_running=True)
    async def {start}(
        self,
        duration_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=86_400,
                description="Run for this long, then stop. Omit to run until {stop}.",
            ),
        ] = None,
    ) -> None:
        """TODO: start what the instrument does, and say what it does to the sample.

        With duration_s the command lasts that long and stops at the end; cancelling it
        stops early. Without duration_s it returns at once and runs until {stop}.
        """

    @command(risk=Risk.LOW, stop=True)
    async def {stop}(self) -> None:
        """TODO: stop it, and say in which state that leaves the instrument."""

    @prop
    async def {active}(self) -> bool:
        """True while it runs."""
'''
    test_source = f'''"""The {name} capability follows labmux's conventions and combines with the standard library."""

from __future__ import annotations

from labmux.capabilities import STANDARD
from labmux.lint import lint_capability

from {name} import {class_name}


def test_follows_the_conventions() -> None:
    assert lint_capability({class_name}, library=STANDARD) == []
'''
    written: list[Path] = []
    _write(module, source, force, written)
    _write(test, test_source, force, written)
    return Scaffold(
        root=base,
        files=tuple(written),
        next_steps=(
            f"edit {module}: replace the example members and every TODO",
            f"pytest {test}",
            f"labmux new-driver mylab.my_device --capability {module}:{class_name}   # a driver for it",
            "to use it by its id in lab configurations: register it in your package's pyproject.toml "
            f"(see the docstring of {module}) and pip install -e the package",
        ),
    )


# -- what is unfinished ----------------------------------------------------------------------------


def _only_raises_not_implemented(fn: Callable[..., Any]) -> bool:
    """``True`` if the body of ``fn`` is a docstring and ``raise NotImplementedError(...)``, nothing else."""
    import ast

    try:
        source = textwrap.dedent(inspect.getsource(fn))
        tree = ast.parse(source)
    except (OSError, TypeError, SyntaxError):
        return False
    node = tree.body[0] if tree.body else None
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Raise) or body[0].exc is None:
        return False
    exc = body[0].exc
    target = exc.func if isinstance(exc, ast.Call) else exc
    return isinstance(target, ast.Name) and target.id == "NotImplementedError"


def unfinished_members(driver_cls: type) -> list[str]:
    """The commands, properties and ``stop`` of a driver class whose body only raises ``NotImplementedError``.

    This is how a scaffold marks what is left to write; ``labmux check
    --driver`` reports it.  Methods the class inherits from labmux itself are
    not looked at.
    """
    from labmux.capability import class_interface
    from labmux.device import Device

    if not (isinstance(driver_cls, type) and issubclass(driver_cls, Device)):
        return []
    try:
        interface = class_interface(driver_cls)
    except ConfigurationError:
        return []
    names = [*interface.commands, *interface.properties, "stop"]
    out: list[str] = []
    for member in names:
        try:
            fn = inspect.getattr_static(driver_cls, member)
        except AttributeError:
            continue
        module = getattr(fn, "__module__", "") or ""
        if module == "labmux" or module.startswith("labmux."):
            continue
        if inspect.isfunction(fn) and _only_raises_not_implemented(fn):
            out.append(member)
    return out
