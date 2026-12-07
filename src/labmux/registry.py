"""The plugin registry: how labmux finds drivers, capabilities, transports,
simulators, safety rules and model backends - its own and everybody else's.

Extending labmux never requires changing labmux.  A separate package adds to
any of the groups below by declaring `entry points`_ in its ``pyproject.toml``::

    [project.entry-points."labmux.drivers"]
    "acme.thermo_bath" = "acme_labmux.bath:ThermoBath"

    [project.entry-points."labmux.capabilities"]
    acme_plasma_etching = "acme_labmux.capabilities:PlasmaEtching"

After ``pip install`` the driver is available to every lab configuration as
``driver: acme.thermo_bath``.  The built-in plugins are listed in
:mod:`labmux._builtins` and are resolved through exactly the same code.

==================  =====================================================
group               what a name resolves to
==================  =====================================================
``drivers``         a :class:`labmux.device.Device` subclass
``capabilities``    a :class:`labmux.capability.Capability` definition
``transports``      a :class:`labmux.transports.base.BaseTransport` subclass
``simulators``      a simulated implementation of the capability named by
                    the entry (a mixin class), used to build generic twins
``safety_rules``    a :class:`labmux.safety.rules.SafetyRule` subclass
``backends``        a :class:`labmux.agent.ModelBackend` subclass: the model
                    provider behind ``labmux chat`` and the browser chat
==================  =====================================================

.. _entry points: https://packaging.python.org/en/latest/specifications/entry-points/
"""

from __future__ import annotations

import contextlib
import difflib
import importlib
import logging
import re
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from labmux.errors import ConfigurationError

if TYPE_CHECKING:
    from labmux.device import Device

__all__ = [
    "GROUPS",
    "Plugin",
    "Registry",
    "load_plugin_module",
    "load_python_file",
    "registry",
    "resolve_driver",
    "resolve_reference",
]

log = logging.getLogger(__name__)

#: Group name -> entry-point group.
GROUPS: dict[str, str] = {
    "drivers": "labmux.drivers",
    "capabilities": "labmux.capabilities",
    "transports": "labmux.transports",
    "simulators": "labmux.simulators",
    "safety_rules": "labmux.safety_rules",
    "backends": "labmux.backends",
}

#: Group name -> what one of its members is called in a message.
_ONE: dict[str, str] = {
    "drivers": "driver",
    "capabilities": "capability",
    "transports": "transport",
    "simulators": "simulator",
    "safety_rules": "safety rule",
    "backends": "backend",
}


#: What a driver's registry name looks like: ``vendor.model``, lowercase.
_DRIVER_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9][a-z0-9_]*)+$")


def _import(target: str) -> Any:
    """Import ``package.module:attribute`` (``attribute`` may be dotted)."""
    module_name, sep, attr = target.partition(":")
    if not sep or not module_name or not attr:
        raise ConfigurationError(f"cannot import {target!r}", hint="Use the form 'package.module:ClassName'.")
    obj: Any = _import_module(module_name)
    try:
        for part in attr.split("."):
            obj = getattr(obj, part)
    except AttributeError:
        raise ConfigurationError(f"module {module_name!r} has no attribute {attr!r}") from None
    return obj


def _import_module(module_name: str) -> Any:
    """Import a module by name; whatever its code raises becomes a :class:`ConfigurationError`."""
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        missing = getattr(exc, "name", None)
        hint = None
        if missing and not module_name.startswith(missing):
            hint = (
                f"The Python package {missing!r} is not installed. If it is an optional "
                "dependency of labmux, install the matching extra, e.g. "
                "pip install 'labmux[serial]'."
            )
        elif missing and module_name.startswith(missing):
            hint = (
                "To load a file that sits next to the lab configuration, name it as a path: "
                f"'./{module_name.replace('.', '/')}.py' (with ':ClassName' where a class is meant)."
            )
        raise ConfigurationError(f"cannot import {module_name!r}: {exc}", hint=hint) from exc
    except ConfigurationError as exc:
        raise ConfigurationError(f"{module_name!r} failed to load: {exc.message}", hint=exc.hint) from exc
    except Exception as exc:  # plugin code: anything it raises while it is imported
        raise ConfigurationError(f"{module_name!r} failed to load: {type(exc).__name__}: {exc}") from exc


def load_python_file(path: Path) -> Any:
    """Import a stand-alone Python file as a module (once per file).

    While the file is imported, its directory is at the front of
    ``sys.path`` - as for a script that Python runs - so that a driver, its
    capability and its emulator can live in sibling files that import each
    other by name (``from ph_capability import PhMeasurement``).  Import
    siblings at the top of the file: the directory is importable only while
    the file loads.  Whatever the file's code raises becomes a
    :class:`ConfigurationError` that names the file.
    """
    import importlib.util
    import sys

    path = path.resolve()
    if not path.is_file():
        raise ConfigurationError(f"Python file {path} does not exist")
    name = "labmux_local_" + "".join(c if c.isalnum() else "_" for c in str(path.with_suffix("")))
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ConfigurationError(f"cannot load Python file {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    folder = str(path.parent)
    sys.path.insert(0, folder)
    try:
        spec.loader.exec_module(module)
    except ConfigurationError as exc:
        sys.modules.pop(name, None)
        raise ConfigurationError(f"{path} failed to load: {exc.message}", hint=exc.hint) from exc
    except Exception as exc:
        sys.modules.pop(name, None)
        raise ConfigurationError(f"{path} failed to load: {type(exc).__name__}: {exc}") from exc
    finally:
        with contextlib.suppress(ValueError):  # the file's code may have removed it itself
            sys.path.remove(folder)
    return module


def _python_file(ref: str, base_dir: Path | None) -> Path:
    path = Path(ref).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path


def resolve_reference(
    ref: str,
    group: str,
    *,
    base_dir: Path | None = None,
    registry: Registry | None = None,
    where: str = "",
) -> Any:
    """Turn a reference written in a lab configuration into the object it names.

    The one resolver for ``driver:``, a transport's ``type:`` and a safety
    rule's ``use:``.  Three forms are accepted:

    * a name registered in ``group`` - ``serial``, ``quiet_hours``;
    * an import path - ``mylab.rules:QuietHours``;
    * a Python file and an attribute in it - ``./my_rules.py:QuietHours``,
      relative to ``base_dir`` (the configuration file's directory).  See
      :func:`load_python_file`: the file may import its siblings.

    Any failure - a name that is not registered, a module that cannot be
    imported, code that raises while it is loaded - is a
    :class:`ConfigurationError` that names the reference and ``where`` it was
    written (``"safety.rules[0].use"``).
    """
    reg = registry if registry is not None else globals()["registry"]
    label = f"{where}: " if where else ""
    if not isinstance(ref, str) or not ref.strip():
        raise ConfigurationError(f"{label}a reference to a {_ONE.get(group, group)} is missing or empty")
    ref = ref.strip()
    module_part, sep, attr = ref.rpartition(":")
    try:
        if sep and module_part.lower().endswith(".py"):
            path = _python_file(module_part, base_dir)
            obj: Any = load_python_file(path)
            try:
                for part in attr.split("."):
                    obj = getattr(obj, part)
            except AttributeError:
                raise ConfigurationError(f"{path} defines no {attr!r}") from None
            return obj
        if sep:
            return _import(ref)
        return reg.get(group, ref)
    except ConfigurationError as exc:
        if not where:
            raise
        raise ConfigurationError(f"{label}{ref!r}: {exc.message}", hint=exc.hint) from exc


def load_plugin_module(ref: str, *, base_dir: Path | None = None, where: str = "plugins") -> Any:
    """Import a module named under ``plugins:`` - ``package.module`` or ``./file.py``.

    Relative paths are taken from ``base_dir``; a file may import its
    siblings (:func:`load_python_file`).  Any failure is a
    :class:`ConfigurationError` that names the plugin.
    """
    if not isinstance(ref, str) or not ref.strip():
        raise ConfigurationError(f"{where}: a plugin entry is empty")
    ref = ref.strip()
    try:
        if ref.lower().endswith(".py"):
            return load_python_file(_python_file(ref, base_dir))
        return _import_module(ref)
    except ConfigurationError as exc:
        raise ConfigurationError(f"{where}: plugin module {ref!r}: {exc.message}", hint=exc.hint) from exc


@dataclass
class Plugin:
    """One registered extension.  Loaded on first use."""

    group: str
    name: str
    #: ``package.module:attribute``; empty for objects registered at run time.
    target: str
    #: Who provides it: ``labmux``, a distribution such as ``acme-labmux 1.2``, or ``runtime``.
    origin: str
    _object: Any = field(default=None, repr=False)

    def load(self) -> Any:
        if self._object is None:
            self._object = _import(self.target)
        return self._object


class Registry:
    """All plugins of all groups, from three sources.

    1. the built-ins shipped with labmux;
    2. entry points of installed packages;
    3. objects registered at run time with :meth:`register` (handy in scripts
       and tests).

    A later source can never replace an earlier name: a package that tried to
    redefine ``ika.hotplate`` would be changing what a lab's configuration
    means, so the clash is reported in :attr:`problems` and the newcomer is
    ignored.
    """

    def __init__(self, *, load_entry_points: bool = True) -> None:
        self._plugins: dict[str, dict[str, Plugin]] = {group: {} for group in GROUPS}
        self._scanned = not load_entry_points
        #: Problems found while collecting plugins (clashes, broken entry points).
        self.problems: list[str] = []
        from labmux._builtins import BUILTINS

        for group, entries in BUILTINS.items():
            for name, target in entries.items():
                self._plugins[group][name] = Plugin(group, name, target, "labmux")

    # -- collecting -------------------------------------------------------

    def _scan(self) -> None:
        if self._scanned:
            return
        self._scanned = True
        for group, ep_group in GROUPS.items():
            try:
                found = metadata.entry_points(group=ep_group)
            except Exception as exc:  # a broken installed package must not break labmux
                self.problems.append(f"could not read entry points for {ep_group}: {exc}")
                continue
            for ep in found:
                dist = getattr(ep, "dist", None)
                origin = f"{dist.name} {dist.version}" if dist is not None else "unknown package"
                existing = self._plugins[group].get(ep.name)
                if existing is not None:
                    if existing.target != ep.value:
                        self.problems.append(
                            f"{origin} declares {_ONE[group]} {ep.name!r}, which is already "
                            f"provided by {existing.origin}; ignored"
                        )
                    continue
                if group == "drivers" and not _DRIVER_NAME.match(ep.name):
                    # Kept (a configuration may already use it), but said where plugins are listed.
                    self.problems.append(
                        f"{origin} declares driver {ep.name!r}, which is not a valid driver name: "
                        "lowercase and dot-separated, prefixed with something its author owns "
                        "(e.g. 'acme.thermo_bath')"
                    )
                self._plugins[group][ep.name] = Plugin(group, ep.name, ep.value, origin)

    def register(self, group: str, name: str, obj: Any, *, origin: str = "runtime") -> None:
        """Register an object directly, without packaging it.

        ::

            from labmux.registry import registry
            registry.register("drivers", "mylab.stirrer", MyStirrer)
        """
        self._group(group)
        self._scan()
        existing = self._plugins[group].get(name)
        if existing is not None and existing._object is not obj:
            raise ConfigurationError(
                f"{_ONE[group]} {name!r} is already provided by {existing.origin}",
                hint="Choose another name; prefix it with something you own.",
            )
        target = obj if isinstance(obj, str) else ""
        self._plugins[group][name] = Plugin(
            group, name, target, origin, None if isinstance(obj, str) else obj
        )

    def unregister(self, group: str, name: str) -> None:
        """Remove a run-time registration (for tests)."""
        self._group(group).pop(name, None)

    # -- looking up -------------------------------------------------------

    def _group(self, group: str) -> dict[str, Plugin]:
        try:
            return self._plugins[group]
        except KeyError:
            raise ConfigurationError(
                f"unknown plugin group {group!r}", hint=f"Groups: {', '.join(GROUPS)}."
            ) from None

    def plugins(self, group: str) -> list[Plugin]:
        """Every plugin of a group, sorted by name.  Loads nothing."""
        self._scan()
        return sorted(self._group(group).values(), key=lambda p: p.name)

    def names(self, group: str) -> list[str]:
        return [plugin.name for plugin in self.plugins(group)]

    def has(self, group: str, name: str) -> bool:
        self._scan()
        return name in self._group(group)

    def get(self, group: str, name: str) -> Any:
        """Load and return the plugin ``name`` of ``group``."""
        self._scan()
        plugins = self._group(group)
        plugin = plugins.get(name)
        if plugin is None:
            close = difflib.get_close_matches(name, list(plugins), n=3, cutoff=0.5)
            hint = (
                f"did you mean {' or '.join(repr(c) for c in close)}?"
                if close
                else f"run 'labmux plugins' to list the available {group.replace('_', ' ')}."
            )
            if group == "drivers" and "." in name:
                # Looks like a name of the user's own package ('labmux new-driver acme.bath'), which
                # is registered only once that package is installed.
                hint += (
                    " If it is a driver of your own package, install the package (pip install -e PATH) "
                    "or name the driver by its file (path/to/driver.py:Class; 'labmux check --driver' "
                    "also takes the file alone)."
                )
            raise ConfigurationError(f"unknown {_ONE[group]} {name!r}", hint=hint)
        try:
            return plugin.load()
        except ConfigurationError as exc:
            module = plugin.target.partition(":")[0]
            cause = exc.__cause__
            if (
                plugin.origin not in ("labmux", "runtime")
                and isinstance(cause, ModuleNotFoundError)
                and cause.name
                and (module == cause.name or module.startswith(f"{cause.name}."))
            ):
                # An installed package's entry point, not a file next to the configuration: the
                # './file.py' advice of the import does not apply.
                raise ConfigurationError(
                    f"{_ONE[group]} {name!r} (from {plugin.origin}) could not be loaded: its entry point "
                    f"names a module that does not exist ({module})",
                    hint=f"The package {plugin.origin.split()[0]} is broken or out of date: reinstall or "
                    "upgrade it, or report it to its author. 'labmux plugins' lists what is installed.",
                ) from exc
            raise ConfigurationError(
                f"{_ONE[group]} {name!r} (from {plugin.origin}) could not be loaded: {exc.message}",
                hint=exc.hint,
            ) from exc
        except Exception as exc:
            raise ConfigurationError(
                f"{_ONE[group]} {name!r} (from {plugin.origin}) failed to load: {type(exc).__name__}: {exc}"
            ) from exc


#: The process-wide registry.
registry = Registry()


def resolve_driver(
    ref: str, *, base_dir: Path | None = None, registry: Registry | None = None
) -> type[Device]:
    """Turn the ``driver:`` value of a lab configuration into a device class.

    Four forms are accepted: the three of :func:`resolve_reference`

    * a registered name - ``ika.hotplate``;
    * an import path - ``mylab.drivers:Stirrer``;
    * a Python file and a class in it - ``./stirrer.py:Stirrer`` - the quickest
      way to try a driver you are writing (the file may import its siblings,
      such as the capability it implements);

    and a declarative driver file - ``./drivers/acme_bath.yaml``.  Relative
    file paths are resolved against the configuration file's directory.
    """
    from labmux.device import Device

    if not isinstance(ref, str) or not ref.strip():
        raise ConfigurationError("a device needs a 'driver'")
    ref = ref.strip()
    if ref.lower().endswith((".yaml", ".yml")):
        from labmux.declarative import load_driver_file

        loaded: type[Device] = load_driver_file(_python_file(ref, base_dir))
        return loaded
    cls: Any = resolve_reference(ref, "drivers", base_dir=base_dir, registry=registry)
    if not (isinstance(cls, type) and issubclass(cls, Device)):
        raise ConfigurationError(f"driver {ref!r} resolves to {cls!r}, which is not a labmux Device subclass")
    driver_cls: type[Device] = cls
    return driver_cls
