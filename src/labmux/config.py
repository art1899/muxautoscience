"""Lab configuration: one YAML file that says what is on the bench.

::

    lab:
      name: Bench 3
      description: Shared sample-prep bench in room 2.14.

    safety:
      confirm_at: moderate          # ask a human at this risk level and above
      allow:
        - {device: shaker_1, command: "*", max_risk: moderate, reason: routine mixing}

    devices:
      shaker_1:
        driver: sim.heater_shaker   # a registered name, 'pkg.module:Class',
                                    # './my_driver.py:Class' or './my_driver.yaml'
        name: Heater-shaker, left
        notes: Holds a 96-well plate. Never above 70 degC with PCR plates.
        limits:
          set_temperature: {temperature_c: {max: 70}}

      balance_1:
        driver: mettler.sics_balance
        transport: {type: serial, port: /dev/ttyUSB0, baudrate: 9600}

Two optional sections configure the front ends rather than the lab itself:
``agent:`` (the built-in chat agent: ``backend``, ``model``, ``instructions``,
``options``, ``limits``) and ``server:`` (``host`` and ``port`` of ``labmux
serve`` and the console).  They are only validated here; this module does not
import the agent package, whose dependencies are optional.

Everything in the file can only make the lab *more* careful than its drivers
are (narrower limits, higher risks, more interlocks) - with one exception that
is spelled out where everyone can review it: ``safety.allow``, the standing
approvals.

A lab configuration is trusted input: it names Python code to load.  Treat it
like code, and keep it out of reach of anything a model can write to.
"""

from __future__ import annotations

import copy
import dataclasses
import difflib
import ipaddress
import math
import os
import re
import types
import typing
from collections.abc import Mapping
from pathlib import Path, PurePath
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictFloat, StrictInt, field_validator
from pydantic import ValidationError as PydanticValidationError

from labmux.audit import AuditLog
from labmux.device import Device, is_simulation_class
from labmux.errors import ConfigurationError, DeviceNotConnectedError, LabmuxError
from labmux.lab import Lab
from labmux.lint import lint_driver_capabilities
from labmux.model import DeviceState, Escalation
from labmux.registry import Registry, load_plugin_module, resolve_driver, resolve_reference
from labmux.registry import registry as default_registry
from labmux.safety.policy import RiskLevel, SafetyPolicy
from labmux.safety.rules import SafetyRule
from labmux.transports.base import BaseTransport, settings_named

__all__ = [
    "AgentConfig",
    "AuditConfig",
    "DeviceConfig",
    "EscalationConfig",
    "LabConfig",
    "LabInfo",
    "ServerConfig",
    "SimulationConfig",
    "StatePaths",
    "UnbuiltDevice",
    "build_lab",
    "config_json_schema",
    "load_config",
    "state_paths",
]

CONFIG_VERSION = 1


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LabInfo(_Model):
    """The ``lab:`` section: what the lab is called and what the model should know about it."""

    #: Shown to operators and to the model.
    name: str = "lab"
    #: Free text about the lab that the model should know: what the bench is
    #: for, house rules, where things are.
    description: str = ""


class AuditConfig(_Model):
    """The ``audit:`` section: where the audit log and its anchors are written, and how."""

    #: Where the audit log is written.  Default: ``<state_dir>/audit.jsonl``.
    path: str | None = None
    #: Force each record to disk before continuing.
    fsync: bool = True
    #: Where anchors (sequence number and hash of the newest record) are
    #: written, so that a shortened or replaced log can be detected.  Default:
    #: next to the log.  It protects best on storage that the account running
    #: labmux cannot rewrite - another volume or a write-once share.
    anchor_path: str | None = None
    #: Write an anchor after this many records (and for the first record of a new log, and
    #: whenever the lab closes).
    anchor_every: int = Field(default=100, ge=1)


class EscalationConfig(_Model):
    """Raise a command's risk when a parameter crosses a threshold."""

    param: str
    risk: RiskLevel
    above: float | None = None
    below: float | None = None
    equals: Any = None
    reason: str = ""

    def build(self) -> Escalation:
        return Escalation(
            param=self.param,
            risk=self.risk,
            above=self.above,
            below=self.below,
            equals=self.equals,
            reason=self.reason,
        )


class DeviceConfig(_Model):
    """One entry of ``devices:``: the driver, its transport and options, and the site's tightening.

    Everything here about limits, risks and escalations can only make the
    device stricter than its driver; loosening is done in ``safety.allow``.
    """

    #: Which driver runs this device (see the module documentation for the forms).
    driver: str
    #: Human-readable name; defaults to the device id.
    name: str | None = None
    #: What the model should know about this particular unit: what is loaded
    #: on it, quirks, house rules.  Shown with the device.
    notes: str = ""
    #: The name of a shared transport from ``transports:``, or an inline
    #: transport section (``{type: serial, port: ...}``).
    transport: str | dict[str, Any] | None = None
    #: Driver-specific options.  A relative path given for an option that the
    #: driver declares as a path (a field annotated ``pathlib.Path`` or
    #: ``Path | None`` in its ``Options``) is taken relative to the directory
    #: of the configuration file, as every other path in the file is; the
    #: driver receives it absolute.  Other values are passed on unchanged.
    options: dict[str, Any] = Field(default_factory=dict)
    #: What this unit must report about itself when it connects, e.g.
    #: ``{serial: "B123456789"}`` (``*`` is a wildcard).  If another instrument
    #: answers, the device stays out of service.  Strongly recommended for
    #: USB/serial instruments, whose port names can change between boots.
    identity: dict[str, str] = Field(default_factory=dict)
    #: Site limits: ``{command: {parameter: {min: .., max: .., allowed: [..]}}}``.
    limits: dict[str, dict[str, dict[str, Any]]] = Field(default_factory=dict)
    #: Raise the risk of commands on this unit: ``{command: high}``.
    risks: dict[str, RiskLevel] = Field(default_factory=dict)
    #: Parameter thresholds that raise risk: ``{command: [{param, above, risk, reason}]}``.
    escalations: dict[str, list[EscalationConfig]] = Field(default_factory=dict)
    #: Opt-in commands to switch on for this unit, e.g. ``[send_raw_command]``.
    #: Drivers mark as opt-in what no site should get by accident; enabling
    #: one here is a deliberate decision that is recorded in the audit log.
    enable: list[str] = Field(default_factory=list)
    #: Replace this device by its simulation.
    simulate: bool = False
    #: How long connecting this device may take, in seconds, at start and on
    #: reconnect - in place of ``safety.connect_timeout_s`` (default 20 s).
    #: For an instrument that initialises itself when connected (a liquid
    #: handler homing its axes); the others should keep failing fast.
    connect_timeout_s: float | None = Field(default=None, gt=0, le=3600)
    #: Set to ``false`` to keep a device in the file without loading it.
    enabled: bool = True


class SimulationConfig(_Model):
    """Defaults for every simulated device in the lab."""

    #: Run simulated processes this many times faster than real time.
    time_scale: float = Field(default=1.0, gt=0, le=100_000)
    #: Seed for simulated measurement noise.
    seed: int | None = None


def _json_problem(value: Any, where: str) -> str | None:
    """Where ``value`` stops being JSON-compatible data, or ``None`` if it is.

    JSON-compatible: ``None``, booleans, finite numbers, strings, and lists
    and mappings (with string keys) of these.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else f"{where} is {value!r}, which JSON cannot express"
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                return f"{where} has the key {key!r}, which is not a string"
            problem = _json_problem(item, f"{where}.{key}")
            if problem:
                return problem
        return None
    if isinstance(value, (list, tuple)):
        for n, item in enumerate(value):
            problem = _json_problem(item, f"{where}[{n}]")
            if problem:
                return problem
        return None
    return f"{where} is a {type(value).__name__}, not a JSON value"


def _no_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("expected a number, not true/false")
    return value


class AgentConfig(_Model):
    """The built-in chat agent (``labmux chat``, the chat of the console).

    Read by the front ends.  Nothing in here changes what the lab allows: an
    agent goes through the same safety pipeline as every other caller.
    """

    #: Which model provider to use: a name from the ``backends`` plugin group.
    backend: str = Field(default="anthropic", min_length=1, pattern=r"^\S+$")
    #: The model to ask for; the backend's own default when omitted.
    model: str | None = Field(default=None, min_length=1)
    #: Appended to the agent's system prompt: house rules, tone, language.
    instructions: str = Field(default="", max_length=8000)
    #: Passed to the backend's constructor.  JSON-compatible values only.
    #: Not a place for API keys: this file is read by more people than a
    #: secret should be; backends take credentials from the environment.
    options: dict[str, Any] = Field(default_factory=dict)
    #: Limits of one turn of the conversation: how much the model may do
    #: before control returns to the person.  The names are the fields of
    #: ``labmux.agent.AgentLimits``: ``max_tool_calls_per_turn`` (tool calls
    #: of any kind), ``max_actions_per_turn`` (calls that are not read-only,
    #: dry runs excluded) and ``max_repeated_failures`` (the same call failing
    #: the same way this many times in a row ends the turn); whole numbers.
    #: There is no limit on model calls or time here.  The front end hands
    #: them to the agent, which checks the names; here they are only checked
    #: to be numbers.
    limits: dict[str, StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)]] = Field(
        default_factory=dict
    )

    @field_validator("options")
    @classmethod
    def _options_are_json(cls, value: dict[str, Any]) -> dict[str, Any]:
        problem = _json_problem(value, "options")
        if problem:
            raise ValueError(f"{problem}; options must be JSON-compatible")
        return value


class ServerConfig(_Model):
    """Where ``labmux serve`` and ``labmux console`` listen."""

    #: The address to bind.  The default is reachable from this computer
    #: only; any other address makes the console reachable over the network.
    host: str = Field(default="127.0.0.1", min_length=1, pattern=r"^\S+$")
    port: Annotated[int, BeforeValidator(_no_bool)] = Field(default=8765, ge=1, le=65535)
    #: The address people open when a proxy forwards the console under another
    #: name, e.g. ``https://<codespace>-8765.app.github.dev`` in GitHub
    #: Codespaces: an http or https URL with a host and nothing after it.  Its
    #: host joins the console's allowed ``Host`` values, its origin the
    #: allowed origins; the sign-in link uses it; https makes the cookie
    #: ``Secure``.  No proxy header is ever trusted.  ``--public-url`` wins.
    public_url: str | None = None

    @field_validator("public_url")
    @classmethod
    def _public_url_is_plain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # Imported here: the web package is optional and imports this module's neighbours.
        from labmux.web.security import parse_public_url

        try:
            origin, _host = parse_public_url(value)
        except ConfigurationError as exc:
            raise ValueError(f"{exc.message}. {exc.hint or ''}".strip()) from None
        return origin

    @property
    def loopback(self) -> bool:
        """Whether :attr:`host` is certain to be reachable from this computer only."""
        if self.host.lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host.strip("[]")).is_loopback
        except ValueError:
            return False  # a name: it could resolve to anything


class LabConfig(_Model):
    """The whole configuration file."""

    #: Version of the configuration format.
    labmux: int = CONFIG_VERSION
    lab: LabInfo = Field(default_factory=LabInfo)
    #: Directory for the emergency-stop latch and the audit log.  Default:
    #: ``.labmux`` next to the configuration file.
    state_dir: str | None = None
    audit: AuditConfig = Field(default_factory=AuditConfig)
    safety: SafetyPolicy = Field(default_factory=SafetyPolicy)
    #: Python modules (``package.module`` or ``./file.py``) to import before
    #: devices are built - a place for unpackaged capabilities and rules that
    #: register themselves with :data:`labmux.registry.registry`.
    plugins: list[str] = Field(default_factory=list)
    #: Defaults for simulated devices (``time_scale``, ``seed``).
    simulation: SimulationConfig = Field(default_factory=lambda: SimulationConfig())
    #: Named transports that several devices share (an RS-485 bus, a
    #: multi-channel controller).
    transports: dict[str, dict[str, Any]] = Field(default_factory=dict)
    devices: dict[str, DeviceConfig] = Field(default_factory=dict)
    #: The built-in chat agent; read by the front ends.
    agent: AgentConfig = Field(default_factory=AgentConfig)
    #: Where ``labmux serve`` / ``labmux console`` listen; read by the front ends.
    server: ServerConfig = Field(default_factory=ServerConfig)


def config_json_schema() -> dict[str, Any]:
    """JSON Schema of the configuration file (for editors and validation)."""
    return LabConfig.model_json_schema()


# --------------------------------------------------------------------------
# loading

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _interpolate(value: Any, where: str) -> Any:
    """Replace ``${NAME}`` and ``${NAME:-default}`` in every string of the document."""
    if isinstance(value, str):

        def sub(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            raise ConfigurationError(
                f"{where}: environment variable {name} is not set",
                hint=f"Set it, or give a default with ${{{name}:-value}}.",
            )

        return _ENV_RE.sub(sub, value)
    if isinstance(value, dict):
        return {key: _interpolate(item, f"{where}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_interpolate(item, f"{where}[{n}]") for n, item in enumerate(value)]
    return value


_MERGE_TAG = "tag:yaml.org,2002:merge"


def _repeated_keys(loader: yaml.SafeLoader, root: yaml.Node) -> list[str]:
    """Every key written twice in one mapping of a composed document, as ``line N: ...``, by line.

    Keys are compared as Python compares them once YAML has read them (``yes``
    and ``true`` are one key).  The keys a merge (``<<: *defaults``) brings in
    are not counted: that a key written out replaces a merged one is what a
    merge is for.
    """
    found: list[tuple[int, str]] = []
    visited: set[int] = set()
    todo: list[tuple[yaml.Node, str]] = [(root, "")]
    while todo:
        node, path = todo.pop()
        if id(node) in visited:  # an alias: the same node again
            continue
        visited.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            todo += [(item, f"{path}[{n}]") for n, item in enumerate(node.value)]
            continue
        if not isinstance(node, yaml.MappingNode):
            continue
        first: dict[Any, yaml.ScalarNode] = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode) or key_node.tag == _MERGE_TAG:
                todo.append((value_node, path))
                continue
            key = loader.construct_object(key_node)
            earlier = first.setdefault(key, key_node)
            if earlier is not key_node:
                section = f"in section {path}" if path else "at the top level"
                same = (
                    f"the key {key_node.value!r} appears twice {section}"
                    if earlier.value == key_node.value
                    else f"the keys {earlier.value!r} and {key_node.value!r} {section} are the same key to YAML"
                )
                found.append(
                    (
                        key_node.start_mark.line + 1,
                        f"line {key_node.start_mark.line + 1}: {same} (first on line "
                        f"{earlier.start_mark.line + 1}); the second would silently replace the first",
                    )
                )
            todo.append((value_node, f"{path}.{key_node.value}" if path else str(key_node.value)))
    return [text for _, text in sorted(found)]


def _parse_yaml(text: str, what: str) -> Any:
    """The data of a lab configuration file.

    A key written twice in one section is refused: YAML keeps the last of
    two equal keys and drops the first without a word, so a second
    ``safety:`` block pasted at the end of the file would cancel the first
    one's deny rules and ``confirm_at``, and a second ``limits:`` a site
    limit - while the file still reads as if they applied.  The YAML
    specification requires keys to be unique; :mod:`labmux.declarative`
    refuses them in driver files for the same reason.
    """
    loader = yaml.SafeLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        repeated = _repeated_keys(loader, node)
        if repeated:
            raise ConfigurationError(
                f"{what}: " + "\n  ".join(repeated),
                hint="Merge the two into one section. Settings written under the first would "
                "otherwise be lost (YAML keeps only the last of two equal keys).",
                details={"problems": repeated},
            )
        return loader.construct_document(node)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc)
        context = getattr(exc, "context", None)
        raise ConfigurationError(
            f"{what}: {where}not valid YAML: {problem}" + (f" ({context})" if context else ""),
            hint="Check the indentation near that line: the entries of one section start in the "
            "same column, nested ones further right, and only spaces indent (no tabs). Text that "
            "contains ': ' or starts with '{', '[', '*' or '&' needs quotes.",
        ) from None
    except (ValueError, OverflowError, TypeError) as exc:  # PyYAML's constructors: 2024-13-45 ...
        raise ConfigurationError(
            f"{what}: not valid YAML: a value cannot be read ({exc})",
            hint="Put quotes around values that are meant as text (dates, serial numbers, versions).",
        ) from None
    finally:
        loader.dispose()


def _unwrap(annotation: Any) -> Any:
    """``X`` for ``Annotated[X, ...]`` and for a union of ``X`` with ``None`` (or with plain values)."""
    while typing.get_origin(annotation) is Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        models = [
            a
            for a in map(_unwrap, typing.get_args(annotation))
            if (isinstance(a, type) and issubclass(a, BaseModel)) or typing.get_origin(a) in (dict, list)
        ]
        return models[0] if len(models) == 1 else None
    return annotation


def _fields_at(model: type[BaseModel], loc: tuple[Any, ...]) -> list[str]:
    """The keys the section at ``loc`` of ``model`` takes (empty if it is not a fixed set)."""
    current: Any = model
    for part in loc:
        current = _unwrap(current)
        if isinstance(current, type) and issubclass(current, BaseModel):
            info = current.model_fields.get(str(part))
            current = info.annotation if info is not None else None
        elif typing.get_origin(current) in (dict, list):
            current = typing.get_args(current)[-1]  # one entry of the mapping or list
        else:
            return []
    current = _unwrap(current)
    if isinstance(current, type) and issubclass(current, BaseModel):
        return list(current.model_fields)
    return []


def _explain(
    exc: PydanticValidationError, what: str, model: type[BaseModel] | None = None
) -> ConfigurationError:
    """A validation error of ``model`` (default: :class:`LabConfig`) in the words of a lab configuration."""
    lines = []
    for error in exc.errors():
        loc = tuple(error["loc"])
        path = ".".join(str(part) for part in loc)
        key = str(loc[-1]) if loc else ""
        if error["type"] == "extra_forbidden" and loc:
            known = _fields_at(model or LabConfig, loc[:-1])
            close = difflib.get_close_matches(key, known, n=1, cutoff=0.6)
            advice = f"did you mean {close[0]!r}?" if close else f"known keys: {', '.join(known)}"
            lines.append(f"{path}: unknown key" + (f" ({advice})" if known else ""))
        elif error["type"] == "missing" and loc:
            lines.append(f"{path}: is missing; it is required")
        else:
            lines.append(f"{path or '(top level)'}: {error['msg']}")
    hint = (
        "The driver's documentation lists its options."
        if model is not None
        else "docs/configuration.md describes every section; 'labmux spec' writes config.schema.json, "
        "a JSON Schema of the file that editors can check it against."
    )
    return ConfigurationError(
        f"{what} is not valid:\n  " + "\n  ".join(lines), hint=hint, details={"problems": lines}
    )


def load_config(source: str | os.PathLike[str] | Mapping[str, Any]) -> tuple[LabConfig, Path | None]:
    """Read and validate a configuration.

    Returns the configuration and the directory relative paths resolve
    against (``None`` when ``source`` is a mapping).
    """
    base_dir: Path | None = None
    what = "the lab configuration"
    if isinstance(source, Mapping):
        raw: Any = dict(source)
    else:
        path = Path(source)
        what = str(path)
        try:
            path = path.expanduser()
            what = str(path)
            text = path.read_text(encoding="utf-8")
            base_dir = path.resolve().parent
        except UnicodeDecodeError as exc:
            raise ConfigurationError(
                f"configuration file {path} is not UTF-8 text (byte {exc.start} cannot be read as UTF-8)",
                hint="Save the file with the encoding UTF-8 (most editors offer it under 'Save as'); "
                "a lab configuration is a YAML text file.",
            ) from exc
        except (OSError, RuntimeError) as exc:  # RuntimeError: a home directory that cannot be found
            if isinstance(exc, FileNotFoundError):
                hint = "Create one with 'labmux init', or pass --config."
            elif isinstance(exc, IsADirectoryError) or (
                isinstance(exc, PermissionError) and os.path.isdir(path)  # Windows says "access denied"
            ):
                hint = "Pass the configuration file itself (for example lab.yaml), not its directory."
            else:
                hint = "Check that the file exists and that the account running labmux can read it."
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            raise ConfigurationError(f"cannot read configuration file {path}: {reason}", hint=hint) from exc
        raw = _parse_yaml(text, what)
        if raw is None:
            raw = {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{what} must be a mapping at the top level")
    try:
        raw = _interpolate(raw, "config")
    except RecursionError:  # an alias inside the section it names: &a {x: *a}
        raise ConfigurationError(
            f"{what} is nested too deeply, or an alias (*name) refers to a section that contains it",
            hint="Write the values out instead of referring back to an enclosing section.",
        ) from None
    safety = raw.get("safety")
    if isinstance(safety, dict) and "confirm_at" in safety and safety["confirm_at"] is None:
        # 'confirm_at:' with its value commented out would read as "never ask".
        raise ConfigurationError(
            f"{what}: safety.confirm_at is empty",
            hint="Give the risk level from which a person is asked (low, moderate or high), or "
            "write 'never' to switch approvals off on purpose. Leave the line out for the "
            "default (moderate).",
        )
    version = raw.get("labmux", CONFIG_VERSION)
    if isinstance(version, bool) or not isinstance(version, int):
        # Checked as the format key of a driver file is: a whole number, written as one.
        # 'labmux: "1"' is a natural slip ('labmux spec' writes the descriptor format as text).
        written = version.strip() if isinstance(version, str) else ""
        shown = str(version).lower() if isinstance(version, bool) else repr(version)  # as YAML spells it
        raise ConfigurationError(
            f"{what}: labmux: {shown} is not the number of a configuration format",
            hint=f"Write 'labmux: {written}' (a number, not text)."
            if written.isdigit()
            else f"Write 'labmux: {CONFIG_VERSION}', the configuration format this labmux reads.",
        )
    if version != CONFIG_VERSION:
        raise ConfigurationError(
            f"{what} uses configuration format {version!r}; this labmux reads format {CONFIG_VERSION}",
            hint="Upgrade labmux, or convert the file.",
        )
    try:
        return LabConfig.model_validate(raw), base_dir
    except PydanticValidationError as exc:
        raise _explain(exc, what) from exc


# --------------------------------------------------------------------------
# building


def _transport_defaults(cls: type[Device], driver: str, where: str) -> dict[str, Any]:
    """A driver's ``transport_defaults``, checked; a private copy."""
    defaults: Any = cls.transport_defaults
    what = f"{where}: driver {driver!r}: transport_defaults"
    if not isinstance(defaults, Mapping):
        raise ConfigurationError(
            f"{what} must be a mapping of setting names to values, not a {type(defaults).__name__}",
            hint="This is a mistake in the driver, not in the lab configuration: "
            'transport_defaults = {"baudrate": 9600, ...}.',
        )
    problem = _json_problem(defaults, "transport_defaults")
    if problem:
        raise ConfigurationError(
            f"{what} must be a plain mapping of JSON-compatible values: {problem}",
            hint="This is a mistake in the driver, not in the lab configuration: use only "
            "strings, numbers, booleans, null, lists and mappings with string keys.",
        )
    if "type" in defaults:
        raise ConfigurationError(
            f"{what} must not contain 'type'",
            hint="This is a mistake in the driver: which transport an instrument is connected "
            "through is the site's decision, written in the device's 'transport:' section.",
        )
    return copy.deepcopy(dict(defaults))


#: Driver defaults that describe the instrument's serial port.  Dropped because
#: the site reaches the instrument through another type of transport, they still
#: have to be set somewhere - on the serial-to-Ethernet converter, for example -
#: or the instrument is not reached: the lab says so (see :func:`_make_transport`).
_SERIAL_LINE_SETTINGS = ("baudrate", "bytesize", "parity", "stopbits", "xonxoff", "rtscts", "dsrdtr")


def _applicable(transport_cls: Any, defaults: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The driver defaults that this transport type has a setting for, and those it has not.

    A driver states what its instrument's manual prescribes - usually for the
    interface the instrument has (baud rate, parity).  The site may reach the
    instrument through another type of transport (a serial-to-Ethernet bridge:
    a TCP socket has no baud rate).  A default is passed on only if the
    transport class names the setting (:func:`~labmux.transports.base.settings_named`) - also when
    its constructor takes ``**kwargs``, which would otherwise accept every
    default and fail on it with an error about a setting the site never
    wrote.  The others are left out; the caller decides what to say about
    them.
    """
    named = settings_named(transport_cls)
    passed = {name: value for name, value in defaults.items() if name in named}
    dropped = {name: value for name, value in defaults.items() if name not in named}
    return passed, dropped


def _make_transport(
    section: Mapping[str, Any],
    where: str,
    registry: Registry,
    *,
    defaults: Mapping[str, Any] | None = None,
    base_dir: Path | None = None,
    warnings: list[str] | None = None,
) -> BaseTransport:
    """Create a transport from a ``transport:`` section.

    The ``type`` is resolved like every plugin reference
    (:func:`labmux.registry.resolve_reference`): a registered name,
    ``package.module:Class`` or ``./file.py:Class``.

    :param defaults: the driver's ``transport_defaults`` when the section is a
        device's own: merged under the section, which wins key by key.  The
        section alone says which ``type`` of transport it is.  Shared
        transports (``transports:``) are built without driver defaults.  A
        default the transport type has no setting for is left out (see
        :func:`_applicable`).  That is said once, in ``warnings``, only when
        it changes how the instrument is reached: the serial line settings
        (baud rate, framing, handshake) of a real instrument reached through
        a transport without them - they then have to be set on whatever
        converts to the serial line.  Any other default left out belongs to
        a type of transport the site does not use, and is left out silently;
        so is everything for a simulated transport, which reaches nothing.
    """
    params = dict(section)
    kind = params.pop("type", None)
    if not isinstance(kind, str):
        raise ConfigurationError(
            f"{where}: a transport needs a 'type'",
            hint=f"Available types: {', '.join(registry.names('transports'))}.",
        )
    cls = resolve_reference(kind, "transports", base_dir=base_dir, registry=registry, where=f"{where}.type")
    if not (isinstance(cls, type) and issubclass(cls, BaseTransport)):
        raise ConfigurationError(f"{where}.type: {kind!r} is {cls!r}, not a labmux transport class")
    missing = sorted(getattr(cls, "__abstractmethods__", ()))
    own_from_config = any("from_config" in vars(k) for k in cls.__mro__[: cls.__mro__.index(BaseTransport)])
    if missing and not own_from_config:
        # labmux would create it, and fail with Python's "Can't instantiate abstract class".  (A
        # plugin with a from_config of its own decides itself what it creates.)
        raise ConfigurationError(
            f"{where}.type: transport plugin {kind!r} ({cls.__name__}) does not implement {', '.join(missing)}",
            hint="A transport class must define these methods of labmux.transports.base.BaseTransport. "
            "That is a defect of the plugin: report it to its author, or choose another transport type.",
        )
    dropped: dict[str, Any] = {}
    if defaults:
        passed, dropped = _applicable(cls, defaults)
        params = {**passed, **params}
    try:
        transport = cls.from_config(params)
    except ConfigurationError as exc:
        raise ConfigurationError(f"{where}: {exc.message}", hint=exc.hint) from exc
    except Exception as exc:  # a from_config of the plugin's own
        raise ConfigurationError(
            f"{where}: transport type {kind!r} could not be built from its settings: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(transport, BaseTransport):
        raise ConfigurationError(f"{where}: transport type {kind!r} did not produce a transport")
    transport.type_name = kind
    line = {name: dropped[name] for name in _SERIAL_LINE_SETTINGS if name in dropped}
    if line and warnings is not None and not transport.simulated:
        settings = ", ".join(f"{name}={value!r}" for name, value in line.items())
        warnings.append(
            f"{where}: the driver prescribes the serial line settings {settings}, which transport "
            f"type {kind!r} has no setting for. If the instrument is reached through a "
            "serial-to-Ethernet converter or another adapter, set them there; otherwise it may "
            "not answer."
        )
    return transport


def _make_rules(policy: SafetyPolicy, registry: Registry, base_dir: Path | None) -> list[SafetyRule]:
    rules: list[SafetyRule] = []
    for n, ref in enumerate(policy.rules):
        where = f"safety.rules[{n}].use"
        cls = resolve_reference(ref.use, "safety_rules", base_dir=base_dir, registry=registry, where=where)
        if not (isinstance(cls, type) and issubclass(cls, SafetyRule)):
            raise ConfigurationError(f"{where}: safety rule {ref.use!r} is not a SafetyRule subclass")
        try:
            rule = cls.from_config(ref.options)
        except ConfigurationError as exc:
            raise ConfigurationError(
                f"safety.rules[{n}] ({ref.use!r}): {exc.message}", hint=exc.hint
            ) from exc
        except Exception as exc:  # a from_config of the plugin's own
            raise ConfigurationError(
                f"safety.rules[{n}] ({ref.use!r}): the rule could not be built from its options: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(rule, SafetyRule) or not rule.name:
            raise ConfigurationError(f"{where}: safety rule {ref.use!r} must define a 'name'")
        rules.append(rule)
    return rules


def _is_path_field(annotation: Any) -> bool:
    """Whether an options field is declared as a path: ``Path``, ``Path | None``, ``Optional[Path]``."""
    if isinstance(annotation, type) and issubclass(annotation, PurePath):
        return True
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        return len(args) == 1 and _is_path_field(args[0])
    return False


def _resolve_paths(cls: type[Device], options: Mapping[str, Any], root: Path | None) -> dict[str, Any]:
    """``options`` with relative values of path fields made absolute against ``root``.

    Only fields that the driver's ``Options`` declares as paths are touched,
    and only string values (``~`` is expanded): a relative path in a
    configuration file means "next to this file" wherever it appears.
    """
    out = dict(options)
    fields = getattr(cls.Options, "model_fields", {})
    for name, value in options.items():
        info = fields.get(name)
        if info is None or not isinstance(value, str) or not value or not _is_path_field(info.annotation):
            continue
        path = Path(value).expanduser()
        if not path.is_absolute() and root is not None:
            path = root / path
        out[name] = str(path)
    return out


def _build_device(
    device_id: str,
    cfg: DeviceConfig,
    cls: type[Device],
    *,
    simulate: bool,
    shared: dict[str, BaseTransport],
    shared_types: Mapping[str, Any],
    registry: Registry,
    warnings: list[str],
    sim_options: dict[str, Any],
    root: Path | None,
) -> Device:
    where = f"device {device_id!r}"
    cfg = cfg.model_copy(update={"options": _resolve_paths(cls, cfg.options, root)})
    common: dict[str, Any] = {"name": cfg.name, "options": cfg.options, "notes": cfg.notes}
    transport_defaults = _transport_defaults(cls, cfg.driver, where)
    # The lab's 'simulation:' settings (time_scale, seed) are defaults for the
    # options of the same name of whatever simulates this device: a simulator
    # class, a real driver run against its own emulator, a driver that
    # simulates itself.  What the site wrote for the device wins.
    fields = getattr(cls.Options, "model_fields", {})
    simulated_options = {**{k: v for k, v in sim_options.items() if k in fields}, **cfg.options}

    if is_simulation_class(cls):
        if cfg.transport is not None:  # as for any driver that uses no transport (below)
            warnings.append(f"{where}: driver {cfg.driver!r} uses no transport; 'transport' is ignored")
        common["options"] = simulated_options
        return cls(device_id, simulated=True, **common)

    if simulate:
        if cls.transport_kind is not None:
            try:
                options = cls.Options.model_validate(simulated_options)
            except PydanticValidationError as exc:
                raise _explain(exc, f"{where}: options", cls.Options) from exc
            sim_transport = cls.simulator(options)
            if sim_transport is not None and not (
                isinstance(sim_transport, BaseTransport) and sim_transport.simulated
            ):
                raise ConfigurationError(
                    f"{where}: driver {cfg.driver!r}: simulator() returned {sim_transport!r}, which is "
                    "not a simulated transport",
                    hint="This is a defect in the driver: simulator() returns an EmulatedTransport "
                    "around a protocol emulator, or None. A simulation must never reach an instrument.",
                )
            if sim_transport is not None:
                common["options"] = simulated_options
                return cls(device_id, transport=sim_transport, simulated=True, **common)
        elif cls.self_simulating:
            common["options"] = simulated_options
            return cls(device_id, simulated=True, **common)
        from labmux.sim.twin import build_twin

        twin_cls, missing = build_twin(cls, registry=registry)
        if missing:
            warnings.append(
                f"{where}: the simulation of driver {cfg.driver!r} is generic and lacks {', '.join(missing)}"
            )
        return twin_cls(device_id, simulated=True, name=cfg.name, notes=cfg.notes, options=sim_options)

    transport: BaseTransport | None = None
    if cls.transport_kind is not None:
        if cfg.transport is None:
            raise ConfigurationError(
                f"{where}: driver {cfg.driver!r} needs a transport",
                hint="Add 'transport: {type: ..., ...}' to the device, or set "
                "'simulate: true' to try it without hardware.",
            )
        kind = (
            shared_types.get(cfg.transport) if isinstance(cfg.transport, str) else cfg.transport.get("type")
        )
        if cls.transport_types and isinstance(kind, str) and kind not in cls.transport_types:
            raise ConfigurationError(
                f"{where}: driver {cfg.driver!r} works only with transports of type "
                f"{', '.join(repr(t) for t in cls.transport_types)}, not {kind!r}",
                hint="Connect the instrument through one of those, or choose another driver. "
                "The driver's author restricted it because the instrument's protocol does not "
                "work over other kinds of connection.",
            )
        if isinstance(cfg.transport, str):
            if cfg.transport not in shared:
                raise ConfigurationError(
                    f"{where}: no shared transport named {cfg.transport!r}",
                    hint=f"Defined under 'transports:': {', '.join(shared_types) or '(none)'}.",
                )
            # Configured where it is defined: no driver defaults (two drivers could disagree).
            transport = shared[cfg.transport]
        else:
            transport = _make_transport(
                cfg.transport,
                f"{where}: transport",
                registry,
                defaults=transport_defaults,
                base_dir=root,
                warnings=warnings,
            )
    elif cfg.transport is not None:
        warnings.append(f"{where}: driver {cfg.driver!r} uses no transport; 'transport' is ignored")
    return cls(device_id, transport=transport, **common)


def _check_driver_name(cls: type[Device], ref: str, registry: Registry) -> None:
    """Refuse a driver class whose own ``driver`` name is registered to another driver.

    Operators and the audit log see the name the configuration used
    (:attr:`labmux.device.Device.driver_name`); a class that carries the
    registry name of a different driver - a plugin's ``driver =
    "mettler.sics_balance"``, a site file copied from a built-in - would
    still pass for that driver wherever its own name is read.
    """
    claimed = cls.driver
    if not claimed or not registry.has("drivers", claimed):
        return
    try:
        registered = registry.get("drivers", claimed)
    except ConfigurationError:
        registered = None  # cannot be loaded: then it is not this class either
    if registered is cls:
        return
    raise ConfigurationError(
        f"driver {ref!r} ({cls.__module__}:{cls.__qualname__}) calls itself {claimed!r}, which is the "
        "registry name of another driver",
        hint="A driver's 'driver' name must be its own: give the class a name of its own (prefixed with "
        "something its author owns, e.g. 'mylab.stirrer'). A class derived from a driver inherits that "
        "driver's name unless it sets one.",
    )


@dataclasses.dataclass(frozen=True)
class StatePaths:
    """Where a lab keeps what must survive a restart (see :func:`state_paths`)."""

    #: The emergency-stop latch and the lock (``None``: the lab keeps no state).
    state_dir: Path | None
    #: The audit log (``None``: in memory only).
    audit_path: Path | None
    #: The audit log's anchors (``None``: none are written).
    anchor_path: Path | None


def state_paths(
    config: LabConfig, base_dir: str | os.PathLike[str] | None, *, simulate: bool = False
) -> StatePaths:
    """The state directory, audit log and anchor file of a configuration, as :func:`build_lab` uses them.

    Relative paths resolve against ``base_dir`` (the configuration file's
    directory); without one they stay relative, and a lab without a
    ``state_dir`` setting then has no state directory.  The default state
    directory is ``<base_dir>/.labmux``, the default audit log ``audit.jsonl``
    in it, the default anchor file ``<audit log>.anchors.jsonl`` beside the
    log.  With ``simulate`` the state is kept apart from the real lab's: in
    the ``simulated`` sub-directory, and configured audit and anchor files
    get ``.simulated`` before their suffix.  Nothing is created or opened:
    this is what a tool needs that works on the files without building the
    lab (``labmux audit verify`` on a log the lab would refuse to continue).
    """
    root = Path(base_dir) if base_dir is not None else None

    def placed(given: str | os.PathLike[str]) -> Path:
        path = Path(given).expanduser()
        return root / path if not path.is_absolute() and root is not None else path

    def apart(path: Path) -> Path:
        return path.with_name(f"{path.stem}.simulated{path.suffix}") if simulate else path

    state_dir: Path | None = None
    if config.state_dir is not None:
        state_dir = placed(config.state_dir)
    elif root is not None:
        state_dir = root / ".labmux"
    if simulate and state_dir is not None:
        state_dir = state_dir / "simulated"
    audit_path: Path | None = None
    if config.audit.path is not None:
        audit_path = apart(placed(config.audit.path))
    elif state_dir is not None:
        audit_path = state_dir / "audit.jsonl"
    anchor_path: Path | None = None
    if config.audit.anchor_path is not None:
        anchor_path = apart(placed(config.audit.anchor_path))
    elif audit_path is not None:
        anchor_path = audit_path.with_name(audit_path.stem + ".anchors.jsonl")
    return StatePaths(state_dir, audit_path, anchor_path)


def build_lab(
    source: str | os.PathLike[str] | Mapping[str, Any] | LabConfig,
    *,
    simulate: bool = False,
    base_dir: str | os.PathLike[str] | None = None,
    registry: Registry | None = None,
    strict: bool = True,
) -> Lab:
    """Assemble a :class:`~labmux.lab.Lab` from a configuration.

    :param simulate: replace every device by its simulation.  State (the
        emergency-stop latch, the audit log) is then kept in a separate
        ``simulated`` sub-directory so that a dry run can never be mistaken
        for, or interfere with, the real lab's records.
    :param strict: a device that cannot be built - its driver, simulator or
        transport plugin does not load, its settings are wrong - is a
        :class:`ConfigurationError` that names every such device and why
        (the default: a lab does not start without a device it was told to
        have).  With ``strict=False`` each such device is an
        :class:`UnbuiltDevice` instead - listed, in the error state, with no
        commands, refusing to connect - and a lab warning; the rest of the
        lab is built.  For tools that only look (list, describe, read the
        others): one broken plugin must not hide the whole lab.
    """
    reg = registry if registry is not None else default_registry
    if isinstance(source, LabConfig):
        config, found_dir = source, None
    else:
        config, found_dir = load_config(source)
    root = Path(base_dir) if base_dir is not None else found_dir

    paths = state_paths(config, root, simulate=simulate)

    for n, ref in enumerate(config.plugins):
        load_plugin_module(ref, base_dir=root, where=f"plugins[{n}]")

    lab = Lab(
        config.lab.name,
        description=config.lab.description,
        policy=config.safety,
        audit=AuditLog(
            paths.audit_path,
            fsync=config.audit.fsync,
            anchor_path=paths.anchor_path,
            anchor_every=config.audit.anchor_every,
        ),
        state_dir=paths.state_dir,
        rules=_make_rules(config.safety, reg, root),
    )
    lab.warnings += reg.problems

    # A shared transport is built (and later opened) only for a device that is
    # real: a bus whose devices are all simulated must neither need the
    # transport's optional dependency nor open the port.
    users = {
        name: [
            device_id for device_id, cfg in config.devices.items() if cfg.enabled and cfg.transport == name
        ]
        for name in config.transports
    }
    shared: dict[str, BaseTransport] = {}
    left_out: list[str] = []
    if not simulate:
        for name, section in config.transports.items():
            if any(not config.devices[device_id].simulate for device_id in users[name]):
                shared[name] = _make_transport(section, f"transports.{name}", reg, base_dir=root)
            else:
                left_out.append(name)
    if left_out:
        lab.warnings.append(
            "shared transports not built, because no device that is not simulated uses them: "
            + ", ".join(repr(name) for name in left_out)
        )
    shared_types = {name: section.get("type") for name, section in config.transports.items()}

    problems: list[str] = []
    unbuilt: dict[str, str] = {}

    def note(device_id: str, exc: LabmuxError) -> None:
        # Collect every problem so that a config with three mistakes needs one fix-up round.
        hint = f" ({exc.hint})" if exc.hint else ""
        named = f"device {device_id!r}" in exc.message
        text = exc.message if named else f"device {device_id!r}: {exc.message}"
        problems.append(text + hint)
        unbuilt.setdefault(device_id, text + hint)

    classes: dict[str, type[Device]] = {}
    for device_id, cfg in config.devices.items():
        if not cfg.enabled:
            continue
        try:
            cls = resolve_driver(cfg.driver, base_dir=root, registry=reg)
            _check_driver_name(cls, cfg.driver.strip(), reg)
            classes[device_id] = cls
        except LabmuxError as exc:
            note(device_id, exc)

    # The capabilities a plugin brings are held to the conventions of the standard
    # ones: a member that shares a standard member's name would be taken for it.
    linted: set[str] = set()
    for device_id, cls in list(classes.items()):
        findings = lint_driver_capabilities(cls)
        errors = [str(f) for f in findings if f.level == "error"]
        if errors:
            del classes[device_id]
            note(
                device_id,
                ConfigurationError(
                    f"device {device_id!r}: driver {config.devices[device_id].driver!r} implements a "
                    f"capability that breaks the rules of the standard: {'; '.join(errors)}",
                    hint="This is a defect in the capability's plugin, not in the lab configuration: "
                    "labmux.lint.lint_capability(<capability>, library=labmux.capabilities.STANDARD) "
                    "lists what to correct.",
                ),
            )
        for finding in findings:
            if finding.level != "error" and str(finding) not in linted:
                linted.add(str(finding))
                lab.warnings.append(f"capability lint: {finding}")

    # Simulated time may only run fast when nothing real is in the lab.
    all_simulated = bool(classes) and all(
        simulate or config.devices[device_id].simulate or is_simulation_class(cls)
        for device_id, cls in classes.items()
    )
    sim_options = config.simulation.model_dump(exclude_none=True)
    if not all_simulated:
        sim_options["time_scale"] = 1.0

    for device_id, cls in classes.items():
        cfg = config.devices[device_id]
        try:
            device = _build_device(
                device_id,
                cfg,
                cls,
                simulate=simulate or cfg.simulate,
                shared=shared,
                shared_types=shared_types,
                registry=reg,
                warnings=lab.warnings,
                sim_options=sim_options,
                root=root,
            )
            device.expect_identity = dict(cfg.identity)
            # Shown as the configuration names it (see Device.driver_name), not as the class claims.
            device._driver_ref = cfg.driver.strip()
            # A generic twin lacks the driver's device-specific commands, and those
            # the driver adds at run time; site settings for those must not make a
            # dry run fail.
            absent: frozenset[str] = getattr(type(device), "twin_missing", frozenset())
            if getattr(type(device), "twin_of", None) is not None:
                offered = {*device.commands, *device.disabled_commands}
                named = set(cfg.limits) | set(cfg.risks) | set(cfg.escalations) | set(cfg.enable)
                absent = absent | frozenset(named - offered)
            skipped = sorted(
                absent & (set(cfg.limits) | set(cfg.risks) | set(cfg.escalations) | set(cfg.enable))
            )
            if skipped:
                lab.warnings.append(
                    f"device {device_id!r}: settings for {', '.join(skipped)} are not applied "
                    "in this simulation"
                )
            lab.add_device(
                device,
                limits={c: v for c, v in cfg.limits.items() if c not in absent},
                risks={c: v for c, v in cfg.risks.items() if c not in absent},
                escalations={
                    command: [item.build() for item in items]
                    for command, items in cfg.escalations.items()
                    if command not in absent
                },
                enable=[c for c in cfg.enable if c not in absent],
                connect_timeout_s=cfg.connect_timeout_s,
            )
        except LabmuxError as exc:
            note(device_id, exc)
        except Exception as exc:  # the driver's own code (setup(), simulator(), options) raised
            note(
                device_id,
                ConfigurationError(
                    f"device {device_id!r}: driver {cfg.driver!r} failed while the device was built: "
                    f"{type(exc).__name__}: {exc}",
                    hint="This is a defect in the driver, or options it does not expect; see its documentation.",
                ),
            )
    if problems and strict:
        raise ConfigurationError(
            "the lab configuration has problems:\n  " + "\n  ".join(problems),
            details={"problems": problems},
        )
    for device_id, reason in unbuilt.items():
        cfg = config.devices[device_id]
        placeholder = UnbuiltDevice(device_id, reason=reason, name=cfg.name, notes=cfg.notes)
        placeholder._driver_ref = cfg.driver.strip()
        lab.add_device(placeholder)
        lab.warnings.append(f"device {device_id!r} could not be built and is out of service: {reason}")

    if config.simulation.time_scale != 1.0:
        if lab.simulated:
            lab.time_scale = config.simulation.time_scale
        else:
            lab.warnings.append(
                "simulation.time_scale is ignored because the lab contains real devices: "
                "time cannot be sped up for hardware"
            )

    # A policy that reads as protective must protect: every pattern has to
    # match something in this lab; what does less or more than it reads as
    # doing is kept as a warning (see labmux.safety.review).
    unprotective = lab.review()
    if unprotective and not strict and unbuilt:
        # Entries about a device that could not be built match nothing in it; a lab built only to
        # look at it says so instead of refusing to show the rest.
        lab.warnings += unprotective
    elif unprotective:
        raise ConfigurationError(
            "the safety policy has entries that match nothing in this lab:\n  " + "\n  ".join(unprotective),
            hint="Correct the device ids and command names (list_devices and describe_device "
            "show them), or remove the entries.",
            details={"problems": unprotective},
        )

    if not config.server.loopback:
        lab.warnings.append(
            f"server.host is {config.server.host!r}: the console will listen on a network interface: "
            f"{config.server.host}:{config.server.port} can be reached from other computers. Keep "
            "127.0.0.1 unless that is intended and the network is one you trust."
        )

    for rule in config.safety.interlocks:
        target = rule.require.device
        if target in unbuilt and not strict:
            continue  # said above
        if target not in lab.devices:
            raise ConfigurationError(f"safety.interlocks: {rule.require} refers to unknown device {target!r}")
        lab.device(target).property_spec(rule.require.property)
    return lab


class UnbuiltDevice(Device):
    """A device of the configuration that could not be built (:func:`build_lab` with ``strict=False``).

    It keeps the device's place in the lab, so that listing the lab shows it
    and why it is missing: no commands, no properties, the error state, and
    a connection that is refused with the reason.
    """

    def __init__(self, device_id: str, *, reason: str, name: str | None = None, notes: str = "") -> None:
        super().__init__(device_id, name=name, notes=notes)
        self.reason = reason
        self.state = DeviceState.ERROR
        self.last_error = self._refusal().to_dict()

    def _refusal(self) -> ConfigurationError:
        return ConfigurationError(
            f"device {self.id!r} could not be built: {self.reason}",
            hint="An operator must correct the lab configuration or the plugin it names, then "
            "start the lab again.",
        )

    @property
    def description(self) -> str:
        return f"Could not be built: {self.reason}"

    async def connect(self) -> None:
        self.state = DeviceState.ERROR
        raise self._refusal()

    async def stop(self) -> None:
        # Nothing was ever sent to the instrument behind it, so nothing can be stopped or
        # confirmed: a stop of the lab reports it as not confirmed, never as stopped.
        raise DeviceNotConnectedError(
            f"device {self.id!r} could not be built ({self.reason}), so labmux has never reached it and "
            "could not stop it - check it at the instrument",
            hint="Stop it with the instrument's own stop or power switch if in doubt.",
        )
