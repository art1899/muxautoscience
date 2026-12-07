"""Saved automations: a protocol's steps kept under a name, to be handed back to a model.

A scientist who has run a protocol once often wants it again next week, or
the same with one change.  A saved automation is that protocol's steps in a
file, ``automations/<name>.yaml`` next to ``lab.yaml``, with a few words about
where it came from::

    name: elisa-dilution
    description: 1:2 serial dilution, then read the plate
    saved_at: '2026-12-07T10:15:00Z'
    saved_by: operator
    source_job: job-1a2b3c4d
    steps:
    - {device: pipette_1, command: aspirate, params: {volume_ul: 50}}
    - {wait_s: 30}

Nothing runs from a saved file by itself.  :func:`handback_text` turns an
automation into a block of text that is put in front of a model ("run it
again", "make it 1:3 and shake first"); the model then calls
``run_protocol`` with the steps, so every check, the dry run and every
approval apply exactly as for any other request.  The store only checks that
the steps have the shape ``run_protocol`` takes - never against a lab, whose
devices and limits may have changed since the file was written.

The store is deliberately small and strict: a name is lower-case letters,
digits, ``-`` and ``_`` (so it can never be a path), files are written
atomically, read with a safe YAML loader, and bounded in size and in steps.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
from collections.abc import Hashable, Sequence
from pathlib import Path
from typing import Any

import yaml

from labmux.errors import ConfigurationError, InvalidParametersError, LabmuxError
from labmux.protocol import MAX_STEPS, check_step_shapes

__all__ = [
    "MAX_FILE_BYTES",
    "NAME_PATTERN",
    "AutomationExistsError",
    "AutomationNotFoundError",
    "AutomationStore",
    "check_name",
    "handback_text",
    "step_lines",
]

#: What a name may look like: it is also the file name, so it can never be a path.
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
#: Upper bound on the size of one saved automation's file.
MAX_FILE_BYTES = 256 * 1024
_NAME_HINT = (
    "A name is 1 to 63 characters: lower-case letters, digits, '-' and '_', starting with a letter "
    "or digit - for example 'elisa-dilution' or 'plate_wash_2'."
)


class AutomationNotFoundError(LabmuxError):
    """No saved automation has that name."""

    code = "unknown_automation"


class AutomationExistsError(LabmuxError):
    """A saved automation of that name exists and replacing it was not asked for."""

    code = "automation_exists"


def check_name(name: object) -> str:
    """``name`` if it is a valid automation name; raises :class:`InvalidParametersError` otherwise."""
    # fullmatch, not match: '$' also matches before a final newline, so 'plate\n' would pass.
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise InvalidParametersError(f"{str(name)[:80]!r} is not a valid automation name", hint=_NAME_HINT)
    return name


#: Bounds on what a saved file may hold once read; a file edited by hand can be anything.
_MAX_DEPTH = 32
_MAX_NODES = 50_000


class _StrictLoader(yaml.SafeLoader):
    """PyYAML's safe loader, minus anchors and aliases, duplicate keys and unbounded nesting.

    labmux never writes anchors, so a file with them was edited by hand; refusing
    them keeps a few lines of aliases from growing into gigabytes ("billion
    laughs") or a loop when the steps are checked and turned into JSON.
    """

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._lm_depth = 0
        self._lm_nodes = 0

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        event = self.peek_event()  # type: ignore[no-untyped-call]
        line = event.start_mark.line + 1
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise yaml.YAMLError(f"line {line}: anchors and aliases (&name, *name) are not allowed")
        self._lm_nodes += 1
        if self._lm_nodes > _MAX_NODES:
            raise yaml.YAMLError(f"it holds more than {_MAX_NODES} values")
        self._lm_depth += 1
        if self._lm_depth > _MAX_DEPTH:
            raise yaml.YAMLError(f"line {line}: nested more than {_MAX_DEPTH} levels deep")
        try:
            return super().compose_node(parent, index)
        finally:
            self._lm_depth -= 1

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                key = self.construct_object(key_node)
                if isinstance(key, Hashable) and key in seen:
                    raise yaml.YAMLError(
                        f"line {key_node.start_mark.line + 1}: the key {key_node.value!r} appears twice"
                    )
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


class _PlainDumper(yaml.SafeDumper):
    """Never writes anchors: :class:`_StrictLoader` refuses them."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _devices(steps: Sequence[dict[str, Any]]) -> list[str]:
    """The ids of the devices the steps name, in order of first mention."""
    found: list[str] = []
    for step in steps:
        inner = step.get("wait_until") or step.get("read") or step
        device = inner.get("device") if isinstance(inner, dict) else None
        if isinstance(device, str) and device not in found:
            found.append(device)
    return found


class AutomationStore:
    """The saved automations in one directory - ``automations/`` next to ``lab.yaml``.

    The directory is created on the first save.  Every method raises
    :class:`~labmux.errors.LabmuxError` subclasses with a hint, never a raw
    ``OSError`` or YAML error.
    """

    def __init__(self, directory: str | os.PathLike[str]) -> None:
        self.directory = Path(directory)

    def __repr__(self) -> str:
        return f"AutomationStore({str(self.directory)!r})"

    # -- paths ---------------------------------------------------------------

    def _path(self, name: str) -> Path:
        """The file of ``name``; refuses anything that does not lie directly in the directory."""
        check_name(name)
        path = self.directory / f"{name}.yaml"
        if path.is_symlink():
            raise ConfigurationError(
                f"the saved automation {name!r} is a symbolic link; labmux does not follow links there",
                hint=f"Replace {path} with a regular file, or delete it.",
            )
        base = self.directory.resolve()
        if path.resolve().parent != base:
            raise InvalidParametersError(
                f"{name!r} does not name a file in {self.directory}", hint=_NAME_HINT
            )
        return path

    # -- writing -------------------------------------------------------------

    def save(
        self,
        name: str,
        steps: Sequence[Any],
        *,
        description: str = "",
        saved_by: str = "",
        source_job: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Save ``steps`` (as ``run_protocol`` takes them) under ``name``; return the automation.

        :raises InvalidParametersError: a bad name.
        :raises ProtocolValidationError: steps that are not steps, or too many.
        :raises AutomationExistsError: the name is taken and ``replace`` is false.
        :raises ConfigurationError: the file is too large or cannot be written.
        """
        path = self._path(name)
        checked = check_step_shapes(list(steps) if isinstance(steps, Sequence) else steps)
        if path.exists() and not replace:
            raise AutomationExistsError(
                f"a saved automation named {name!r} exists already",
                hint="Choose another name, or save again with replace to overwrite it.",
            )
        automation: dict[str, Any] = {
            "name": name,
            "description": " ".join(str(description).split())[:500],
            "saved_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "saved_by": str(saved_by)[:200],
            "source_job": source_job,
            "steps": checked,
        }
        text = yaml.dump(automation, Dumper=_PlainDumper, sort_keys=False, allow_unicode=False, width=110)
        if len(text.encode()) > MAX_FILE_BYTES:
            raise ConfigurationError(
                f"the automation {name!r} would be {len(text.encode())} bytes; at most {MAX_FILE_BYTES} are kept",
                hint="Save a shorter protocol: split it into several automations.",
            )
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            handle, temp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=self.directory)
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as out:
                    out.write(text)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temp, path)
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise ConfigurationError(
                f"could not write the saved automation {name!r} to {self.directory}: {exc.strerror or exc}",
                hint="Check that the directory exists and is writable by the user that runs labmux.",
            ) from None
        return automation

    def delete(self, name: str) -> None:
        """Delete the saved automation ``name``.

        :raises AutomationNotFoundError: there is none of that name.
        """
        path = self.directory / f"{check_name(name)}.yaml"
        if not path.is_symlink() and not path.is_file():
            raise self._missing(name)
        try:
            path.unlink()  # a link is removed, never what it points to
        except FileNotFoundError:
            raise self._missing(name) from None
        except OSError as exc:
            raise ConfigurationError(
                f"could not delete the saved automation {name!r}: {exc.strerror or exc}",
                hint=f"Check the permissions of {self.directory}.",
            ) from None

    # -- reading -------------------------------------------------------------

    def _missing(self, name: str) -> AutomationNotFoundError:
        return AutomationNotFoundError(
            f"no saved automation named {name!r}",
            hint="List the saved automations to see their names; a protocol job can be saved under a name.",
        )

    def load(self, name: str) -> dict[str, Any]:
        """The saved automation ``name``: name, description, saved_at, saved_by, source_job, steps.

        :raises AutomationNotFoundError: there is none of that name.
        :raises ConfigurationError: the file cannot be read or understood.
        """
        path = self._path(name)
        try:
            with path.open("rb") as handle:
                data = handle.read(MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            raise self._missing(name) from None
        except OSError as exc:
            raise ConfigurationError(
                f"could not read the saved automation {name!r}: {exc.strerror or exc}",
                hint=f"Check the permissions of {path}.",
            ) from None
        if len(data) > MAX_FILE_BYTES:
            raise self._bad(name, path, f"it is larger than {MAX_FILE_BYTES} bytes")
        try:
            content = yaml.load(data.decode("utf-8"), Loader=_StrictLoader)  # a safe loader, stricter
        except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
            raise self._bad(name, path, f"it is not valid YAML ({str(exc).splitlines()[0][:120]})") from None
        if not isinstance(content, dict):
            raise self._bad(name, path, "it does not hold a mapping with 'steps'")
        steps = content.get("steps")
        if not isinstance(steps, list) or not steps:
            raise self._bad(name, path, "it has no list of steps")
        if len(steps) > MAX_STEPS:
            raise self._bad(name, path, f"it has {len(steps)} steps; at most {MAX_STEPS} are allowed")
        try:
            checked = check_step_shapes(steps)
        except LabmuxError as exc:
            raise self._bad(name, path, exc.message) from None
        except (RecursionError, ValueError, TypeError) as exc:
            raise self._bad(name, path, f"its steps cannot be read ({type(exc).__name__})") from None
        source = content.get("source_job")
        return {
            "name": name,
            "description": str(content.get("description") or ""),
            "saved_at": str(content.get("saved_at") or ""),
            "saved_by": str(content.get("saved_by") or ""),
            "source_job": str(source) if source else None,
            "steps": checked,
        }

    def _bad(self, name: str, path: Path, why: str) -> ConfigurationError:
        return ConfigurationError(
            f"the saved automation {name!r} cannot be used: {why}",
            hint=f"Fix or delete {path}; save the protocol again from a job to write it afresh.",
        )

    def list(self) -> list[dict[str, Any]]:
        """Summaries of every saved automation, by name: name, description, saved_at, saved_by,
        step_count, devices.  A file that cannot be understood is listed with an ``error``."""
        try:
            names = sorted(
                p.stem
                for p in self.directory.glob("*.yaml")
                if NAME_PATTERN.fullmatch(p.stem) and not p.is_symlink()
            )
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for name in names:
            try:
                automation = self.load(name)
            except AutomationNotFoundError:
                continue  # deleted meanwhile
            except LabmuxError as exc:
                out.append(
                    {
                        "name": name,
                        "description": "",
                        "saved_at": "",
                        "saved_by": "",
                        "step_count": 0,
                        "devices": [],
                        "error": exc.message,
                    }
                )
                continue
            out.append(
                {
                    "name": name,
                    "description": automation["description"],
                    "saved_at": automation["saved_at"],
                    "saved_by": automation["saved_by"],
                    "step_count": len(automation["steps"]),
                    "devices": _devices(automation["steps"]),
                }
            )
        return out


def handback_text(automation: dict[str, Any]) -> str:
    """The text that hands a saved automation's steps back to a model.

    A line naming it, then the steps as a fenced JSON block - exactly what
    ``run_protocol`` takes.  The model is expected to submit them (or a changed
    version) with ``run_protocol``; nothing runs from this text by itself.
    """
    steps = json.dumps(automation.get("steps", []), indent=2, ensure_ascii=True)
    head = f'Saved automation "{automation.get("name", "")}" (steps for run_protocol, JSON):'
    return "\n".join([head, "```json", steps, "```"])


def _value(value: Any) -> str:
    if isinstance(value, float) and not isinstance(value, bool):
        return f"{value:g}"
    return json.dumps(value, ensure_ascii=True) if not isinstance(value, str) else value


def step_lines(steps: Sequence[Any]) -> list[str]:
    """The steps in plain words, one line each, numbered - for a person reading a saved automation."""
    lines: list[str] = []
    for number, step in enumerate(steps, start=1):
        text = json.dumps(step, ensure_ascii=True)[:200]
        if isinstance(step, dict):
            if "command" in step:
                params = step.get("params") or {}
                args = (
                    ", ".join(f"{k}={_value(v)}" for k, v in params.items())
                    if isinstance(params, dict)
                    else ""
                )
                text = f"{step.get('device')}: {step.get('command')}({args})"
                if step.get("label"):
                    text += f'  "{step["label"]}"'
            elif "wait_s" in step:
                text = f"wait {step['wait_s']:g} s" if isinstance(step["wait_s"], (int, float)) else text
            elif isinstance(step.get("wait_until"), dict):
                u = step["wait_until"]
                text = (
                    f"wait until {u.get('device')}.{u.get('property')} {u.get('op')} {_value(u.get('value'))} "
                    f"(give up after {_value(u.get('timeout_s'))} s)"
                )
            elif isinstance(step.get("read"), dict):
                r = step["read"]
                names = ", ".join(map(str, r.get("properties") or [])) or "all properties"
                text = f"read {r.get('device')}: {names}"
        lines.append(f"{number:>3}. {text}")
    return lines
